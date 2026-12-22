"""The Hamza desk: the AI suggests, the Risk Engine checks, a person approves, in PAPER only.

Nothing here can reach a LIVE account.  An idea is held in memory until a person approves or skips
it; approving runs the same preview and single-use send as the manual trade ticket, so the Risk
Engine decides again with fresh prices before anything is sent.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from bot.ai.config import Role
from bot.ai.proposer import ProposalInput, TradeProposer
from bot.core.enums import Mode
from bot.core.money import Money
from bot.interfaces.service import ControlError, ControlPlane
from bot.interfaces.tickets import TicketError
from bot.risk.switch_state import KillSwitchState

__all__ = ["PROPOSAL_TTL", "STRATEGY_ID", "HamzaDesk"]

STRATEGY_ID = "ai_hamza"
PROPOSAL_TTL = timedelta(minutes=15)


@dataclass
class _Idea:
    idea_id: str
    created: datetime
    instrument_key: str
    side: str
    entry: Decimal
    stop: Decimal
    target: Decimal
    reason: str
    account: str
    check: dict[str, Any]

    def form(self) -> dict[str, Any]:
        return {
            "instrument_key": self.instrument_key,
            "side": self.side,
            "limit_price": str(self.entry),
            "stop_price": str(self.stop),
            "target_price": str(self.target),
        }


class HamzaDesk:
    def __init__(
        self,
        *,
        plane: ControlPlane,
        proposer: TradeProposer,
        market: Callable[[str, str], Awaitable[ProposalInput | None]],
        instruments: Sequence[str],
        account: str,
    ) -> None:
        """``market(instrument_key, account)`` returns the current prices and recent bars."""
        self.plane, self.proposer, self.market = plane, proposer, market
        self.instruments, self.account = list(instruments), account
        self._idea: _Idea | None = None
        self._feed: deque[dict[str, Any]] = deque(maxlen=50)
        self._lock = asyncio.Lock()
        self._next = 0
        self._count = 0

    # ------------------------------------------------------------------ helpers
    def _note(self, who: str, text: str) -> None:
        self._feed.appendleft({"at": self.plane.clock.now(), "who": who, "text": text})

    def _blocked(self) -> str | None:
        """Why the desk must not suggest or send anything right now."""
        if self.plane.current_mode() is not Mode.PAPER:
            return "the bot is in live mode, and this screen works with practice money only"
        if self.plane.system.kill_holder.state is not KillSwitchState.ARMED:
            return "the kill switch is on"
        return None

    def _current(self) -> _Idea | None:
        idea = self._idea
        if idea is not None and self.plane.clock.now() - idea.created > PROPOSAL_TTL:
            self._note("Desk", f"The {idea.instrument_key} idea expired before it was answered.")
            self._idea = idea = None
        return idea

    def _positions(self) -> tuple[list[dict[str, Any]], Decimal | None]:
        """Open positions and their open result in the base currency (``None`` if any is unpriced)."""
        base = self.plane.system.base_currency
        rows: list[dict[str, Any]] = []
        total: Decimal | None = Decimal(0)
        for p in self.plane.positions():
            pnl = p.unrealized_pnl
            spec = self.plane.oms.spec_for(p.instrument_key)
            if pnl is not None and spec is not None:
                try:
                    ccy = spec.instrument.currency
                    if ccy != base:
                        fx = self.plane.oms.fx
                        pnl = (
                            fx.convert(Money(amount=pnl, currency=ccy), base).amount if fx else None
                        )
                except Exception:  # no fresh rate: show no number rather than a wrong one
                    pnl = None
            total = None if total is None or pnl is None else total + pnl
            rows.append(
                {
                    "instrument": p.instrument_key,
                    "quantity": p.quantity,
                    "avg_price": p.avg_price,
                    "mark_price": p.mark_price,
                    "stop_price": p.stop_price,
                    "pnl": pnl,
                }
            )
        return rows, total

    def state(self) -> dict[str, Any]:
        idea = self._current()
        positions, open_pnl = self._positions()
        quote = self.plane.oms.quotes.get(idea.instrument_key) if idea else None
        return {
            "mode": self.plane.current_mode().value,
            "blocked": self._blocked(),
            "kill_switch": self.plane.system.kill_holder.state.value,
            "model": self.proposer.gateway.config.model_for(Role.PROPOSER),
            "instruments": self.instruments,
            "proposal": None
            if idea is None
            else {
                "id": idea.idea_id,
                "instrument": idea.instrument_key,
                "side": idea.side,
                "entry": idea.entry,
                "stop": idea.stop,
                "target": idea.target,
                "reason": idea.reason,
                "quantity": idea.check["quantity"],
                "risk_at_stop": idea.check["risk_at_stop"],
                "currency": idea.check["currency"],
                "last": quote.reference_price if quote else None,
                "expires_at": idea.created + PROPOSAL_TTL,
            },
            "feed": list(self._feed),
            "positions": positions,
            "open_pnl": open_pnl,
            "currency": self.plane.system.base_currency,
        }

    def _check(self, idea_form: dict[str, Any], reason: str, user: str) -> dict[str, Any]:
        tickets = self.plane.tickets
        if tickets is None:
            raise ControlError("the trade ticket is not set up in this installation")
        try:
            return tickets.preview(idea_form, [self.account], user=user, idea=(STRATEGY_ID, reason))
        except TicketError as exc:
            raise ControlError(str(exc)) from exc

    # ------------------------------------------------------------------ the AI's turn
    async def think(self) -> None:
        """Ask for one idea on the next instrument.  Never sends an order."""
        async with self._lock:
            if self._current() is not None or not self.instruments:
                return  # one idea at a time: the person answers it first
            if self._blocked():
                return
            key = self.instruments[self._next % len(self.instruments)]
            self._next += 1
            if any(p.instrument_key == key and p.quantity for p in self.plane.oms.positions()):
                self._note("Desk", f"Already holding {key}, so no new idea for it.")
                return
            try:
                data = await self.market(key, self.account)
                if data is None:
                    self._note("Desk", f"No fresh prices for {key}.")
                    return
                out = await self.proposer.propose(data)
            except Exception as exc:  # AI or data feed failed: no idea, nothing else changes
                self._note("Desk", f"No idea for {key}: {type(exc).__name__}.")
                return
            if out.action != "propose":
                self._note("AI", f"{key}: passed. {out.reason}")
                return
            assert out.side and out.entry and out.stop and out.target
            self._note("AI", f"{key}: {out.side} idea. {out.reason}")
            self._count += 1
            idea = _Idea(
                f"H-{self._count}",
                self.plane.clock.now(),
                key,
                out.side,
                out.entry,
                out.stop,
                out.target,
                out.reason,
                self.account,
                {},
            )
            try:
                result = self._check(idea.form(), idea.reason, "hamza-desk")
            except ControlError as exc:
                self._note("Risk Engine", f"Could not check it: {exc}")
                return
            row = result["accounts"][0]
            if not row["would_send"]:
                self._note("Risk Engine", f"Refused: {row['plain'] or row['reason']}")
                return
            idea.check = row
            self._idea = idea
            self._note("Risk Engine", "Passed. Waiting for your approval.")

    # ------------------------------------------------------------------ the person's turn
    def _take(self, idea_id: str) -> _Idea:
        idea = self._current()
        if idea is None or idea.idea_id != idea_id:
            raise ControlError("that idea is gone: it expired or was already answered")
        return idea

    def skip(self, idea_id: str, *, by: str) -> None:
        idea = self._take(idea_id)
        self._idea = None
        self._note("You", f"Skipped the {idea.instrument_key} idea.")

    async def approve(self, idea_id: str, *, by: str, source: str) -> dict[str, Any]:
        async with self._lock:
            idea = self._take(idea_id)
            blocked = self._blocked()
            if blocked:
                raise ControlError(f"nothing was sent: {blocked}")
            account = self.plane.accounts.get(idea.account) if self.plane.accounts else None
            if account is None or account.mode is not Mode.PAPER:
                raise ControlError("nothing was sent: this screen sends to paper accounts only")
            self._idea = None  # one approval, one attempt
            result = self._check(idea.form(), idea.reason, by)
            if not result["ticket_id"]:
                row = result["accounts"][0]
                why = row["plain"] or row["reason"]
                self._note("Risk Engine", f"Refused at approval: {why}")
                raise ControlError(f"nothing was sent. The Risk Engine refused it: {why}")
            basket = await self.plane.ticket_send(result["ticket_id"], by=by, source=source)
            self._note("You", f"Approved. {basket['summary']}")
            return basket
