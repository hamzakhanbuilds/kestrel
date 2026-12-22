"""The Hamza desk: the AI suggests, the Risk Engine checks, a person approves.

PAPER is the default.  LIVE works only when the configuration opts in with a daily loss limit, and
then a person must arm the desk with a 2FA code and approve every trade with another.  The AI has no
way to arm it.  Arming is held in memory: it ends with the trading day, a restart, a mode change or
any use of the kill switch.  An idea is held in memory until a person approves or skips it;
approving runs the same preview and single-use send as the manual trade ticket, so the Risk Engine
decides again with fresh prices before anything is sent.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from bot.ai.config import Role
from bot.ai.proposer import ProposalInput, TradeProposer
from bot.core.enums import Mode
from bot.core.money import Money
from bot.interfaces.service import ControlError, ControlPlane
from bot.interfaces.tickets import LIVE_CODE_REFUSED, TicketError
from bot.risk.switch_state import KillSwitchState

__all__ = ["PROPOSAL_TTL", "STRATEGY_ID", "HamzaDesk", "live_loss_limit"]

STRATEGY_ID = "ai_hamza"
PROPOSAL_TTL = timedelta(minutes=15)


def live_loss_limit(settings: Mapping[str, Any]) -> Decimal | None:
    """The LIVE opt-in in ``ai.hamza``: ``None`` when off.  There is no default limit."""
    live = settings.get("live")
    if live is None:
        return None
    try:
        limit = Decimal(str(live["daily_loss_limit_pct"]))
        if not Decimal(0) < limit <= Decimal(100):
            raise ValueError
    except (KeyError, TypeError, ValueError, ArithmeticError):
        raise ValueError(
            "ai.hamza.live needs daily_loss_limit_pct, a percentage above 0, for example 1"
        ) from None
    if not settings.get("account"):
        raise ValueError("ai.hamza.live needs ai.hamza.account: name the account that may trade")
    return limit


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
    mode: Mode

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
        live_loss_limit_pct: Decimal | None = None,
    ) -> None:
        """``market(instrument_key, account)`` returns the current prices and recent bars.

        ``live_loss_limit_pct`` is the opt-in to LIVE: without it the desk is paper only."""
        self.plane, self.proposer, self.market = plane, proposer, market
        self.instruments, self.account = list(instruments), account
        self.live_loss_limit_pct = live_loss_limit_pct
        self._armed: tuple[Any, ...] | None = None  # what was true when a person armed it
        self._idea: _Idea | None = None
        self._feed: deque[dict[str, Any]] = deque(maxlen=50)
        self._lock = asyncio.Lock()
        self._next = 0
        self._count = 0

    # ------------------------------------------------------------------ helpers
    def _note(self, who: str, text: str) -> None:
        self._feed.appendleft({"at": self.plane.clock.now(), "who": who, "text": text})

    def _arming_key(self) -> tuple[Any, ...]:
        """Changes whenever an arming must stop counting."""
        history = self.plane.system.kill_holder.history
        changed = self.plane.modes.state().changed_at
        return (self.plane.today(), changed, history[-1] if history else None)

    def _problem(self) -> str | None:
        """Why the desk must not work at all right now, armed or not."""
        mode = self.plane.current_mode()
        if mode is Mode.LIVE and self.live_loss_limit_pct is None:
            return "the bot is in live mode, and this screen works with practice money only"
        if self.plane.system.kill_holder.state is not KillSwitchState.ARMED:
            return "the kill switch is on"
        account = self.plane.accounts.get(self.account) if self.plane.accounts else None
        if account is None or account.mode is not mode:
            return f"{self.account} is not a {mode.value} account"
        if mode is not Mode.LIVE:
            return None
        assert self.live_loss_limit_pct is not None
        engine = self.plane.system.effective_limits().max_daily_loss_pct
        if engine > self.live_loss_limit_pct:
            return (
                f"the Risk Engine's daily loss limit is {engine}% and this desk allows "
                f"{self.live_loss_limit_pct}% at most. Lower it on the main dashboard first"
            )
        day = self.plane.today()
        states = [
            self.plane.system.breaker_state(day),
            self.plane.system.account_breaker_state(self.account, day),
        ]
        if any(s.daily_halt for s in states):
            return "today's loss limit has been hit, so there are no new trades until tomorrow"
        return None

    def _is_armed(self) -> bool:
        if self._armed is not None and (
            self.plane.current_mode() is not Mode.LIVE or self._armed != self._arming_key()
        ):
            self._armed = None
            self._note("Desk", "Live trading is off again. Arm it to carry on.")
        return self._armed is not None

    def _blocked(self) -> str | None:
        """Why the desk must not suggest or send anything right now."""
        armed = self._is_armed()
        problem = self._problem()
        if problem is None and self.plane.current_mode() is Mode.LIVE and not armed:
            return "live trading is off until you arm it"
        return problem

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
        mode = self.plane.current_mode()
        blocked = self._blocked()
        armed = self._armed is not None
        return {
            "mode": mode.value,
            "blocked": blocked,
            "armed": armed,
            "can_arm": mode is Mode.LIVE and not armed and self._problem() is None,
            "daily_loss_limit_pct": self.live_loss_limit_pct,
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
                self.plane.current_mode(),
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
    def arm(self, code: str, *, by: str, source: str) -> None:
        """A person switches LIVE on for today.  Nothing the AI does reaches this."""
        if self.plane.current_mode() is not Mode.LIVE:
            raise ControlError("there is nothing to arm: the bot is in paper mode")
        problem = self._problem()
        if problem:
            raise ControlError(f"not armed: {problem}")
        self.plane.confirm_person("hamza_arm", user=by, code=code, source=source)
        self._idea = None
        self._armed = self._arming_key()
        self._note("You", "Armed live trading for today.")

    def disarm(self, *, by: str, source: str) -> None:
        self.plane.record("hamza_disarm", by=by, source=source)
        self._armed, self._idea = None, None
        self._note("You", "Turned live trading off.")

    def _take(self, idea_id: str) -> _Idea:
        idea = self._current()
        if idea is None or idea.idea_id != idea_id:
            raise ControlError("that idea is gone: it expired or was already answered")
        return idea

    def skip(self, idea_id: str, *, by: str) -> None:
        idea = self._take(idea_id)
        self._idea = None
        self._note("You", f"Skipped the {idea.instrument_key} idea.")

    async def approve(
        self, idea_id: str, *, by: str, source: str, code: str | None = None
    ) -> dict[str, Any]:
        async with self._lock:
            idea = self._take(idea_id)
            blocked = self._blocked()
            if blocked:
                raise ControlError(f"nothing was sent: {blocked}")
            mode = self.plane.current_mode()
            if idea.mode is not mode:
                raise ControlError("nothing was sent: the mode changed since this idea was made")
            if mode is Mode.LIVE and not code:
                raise ControlError(f"nothing was sent: {LIVE_CODE_REFUSED}")
            self._idea = None  # one approval, one attempt
            result = self._check(idea.form(), idea.reason, by)
            if not result["ticket_id"]:
                row = result["accounts"][0]
                why = row["plain"] or row["reason"]
                self._note("Risk Engine", f"Refused at approval: {why}")
                raise ControlError(f"nothing was sent. The Risk Engine refused it: {why}")
            try:
                basket = await self.plane.ticket_send(
                    result["ticket_id"], by=by, source=source, code=code
                )
            except ControlError as exc:
                if LIVE_CODE_REFUSED in str(exc):  # refused before sending: the idea still stands
                    self._idea = idea
                raise
            self._note("You", f"Approved. {basket['summary']}")
            return basket
