"""The multi-account trade ticket (Task 9, Phase 6.3).

A ticket is: one instrument, one side, a required stop, and an *explicit list of accounts* to send it to.  Nothing is implicit: the
"active account" the person is looking at is never the target of an order.

``preview`` runs the real Risk Engine checks in dry-run mode for every chosen account (so the numbers are the real ones, never a
second approximation), and returns, per account, the size, the loss at the stop, the notional, and either "would be sent" or the
refusal in plain words.  It also lists warnings (not blocks): an opposite position in the same instrument at another account, and one
idea taking a large share of the total.

``send`` accepts only a ticket that was previewed: it is single use, bound to the person and the accounts, and expires.  A LIVE ticket
also needs a fresh authenticator code; a PAPER one does not.  Sending makes a basket (``bot.oms.baskets``): one independent order per
account, each with its own approval, stop and result.  A leg that fails is reported and never moves to another account.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from bot.accounts import AccountError, AccountRegistry
from bot.core.clock import Clock
from bot.core.enums import Mode, OrderType, Side
from bot.core.orders import Signal
from bot.interfaces.explain import CHECKS
from bot.oms.baskets import Basket, BasketError, BasketManager
from bot.oms.manager import OrderManager
from bot.risk.context import RiskContext
from bot.risk.switch_state import KillSwitchState
from bot.risk.system import RiskSystem
from bot.risk.twofactor import ReArmAuthorizer

__all__ = ["TICKET_TTL", "TicketError", "TradeTickets", "basket_view"]

TICKET_TTL = timedelta(seconds=90)
MAX_IDEA_SHARE_PCT = Decimal(
    25
)  # one idea putting more than this share of total equity to work draws a warning
_HUNDRED = Decimal(100)
STRATEGY_ID = "manual"
DESK_STRATEGY_ID = "ai_hamza"  # the only tickets that may go without a per-order code


class TicketError(RuntimeError):
    """The ticket cannot be used as asked; the message says why, in words for the person."""


@dataclass
class _Ticket:
    ticket_id: str
    user: str
    created: datetime
    signal: Signal
    accounts: list[str]
    live: bool


def _dec(value: Any, name: str, *, required: bool = True) -> Decimal | None:
    if value in (None, ""):
        if required:
            raise TicketError(f"enter the {name}")
        return None
    try:
        d = Decimal(str(value))
    except InvalidOperation:
        raise TicketError(f"the {name} is not a number") from None
    if not d.is_finite() or d <= 0:
        raise TicketError(f"the {name} must be a number above zero")
    return d


def basket_view(basket: Basket) -> dict[str, Any]:
    """A basket as the result card shows it: one row per account, the plain summary on top."""
    rows = []
    for leg in basket.legs:
        if leg.filled:
            outcome = "filled"
        elif leg.has_fill:
            outcome = "partly filled"
        elif leg.state.value in ("refused", "failed", "not_sent"):
            outcome = "rejected" if leg.state.value == "refused" else "failed"
        elif leg.settled:
            outcome = "not filled"
        else:
            outcome = "working"
        rows.append(
            {
                "account_id": leg.account_id,
                "outcome": outcome,
                "quantity": leg.quantity,
                "filled_quantity": leg.filled_quantity,
                "client_order_id": leg.client_order_id,
                "reason": leg.reason,
            }
        )
    return {
        "basket_id": basket.basket_id,
        "state": basket.state.value,
        "instrument": basket.instrument_key,
        "side": basket.side,
        "mode": basket.mode,
        "summary": basket.summary(),
        "legs": rows,
        "created_at": basket.created_at,
    }


class TradeTickets:
    def __init__(
        self,
        *,
        oms: OrderManager,
        system: RiskSystem,
        registry: AccountRegistry,
        baskets: BasketManager,
        clock: Clock,
        risk_context: Callable[[Signal, str], RiskContext],
        listing: Callable[[str, str], str | None] | None = None,
        connection: Callable[[str], tuple[str, str]] | None = None,
        portfolio_equity: Callable[[], Decimal | None] | None = None,
    ) -> None:
        """``listing(instrument_key, account)`` returns why the account's broker cannot trade it (None when it can);
        ``connection(account)`` returns the broker link's ``(state, detail)``."""
        self._oms, self._system, self._registry, self._baskets = oms, system, registry, baskets
        self._clock = clock
        self._risk_context, self._listing, self._connection = risk_context, listing, connection
        self._portfolio_equity = portfolio_equity or (lambda: None)
        self._tickets: dict[str, _Ticket] = {}

    # ------------------------------------------------------------------ building the signal
    def _signal(self, form: Mapping[str, Any], idea: tuple[str, str] | None = None) -> Signal:
        key = str(form.get("instrument_key", "")).strip()
        spec = self._oms.spec_for(key) if key else None
        if spec is None:
            raise TicketError("choose an instrument the bot knows (search by its code)")
        side = {"buy": Side.BUY, "sell": Side.SELL}.get(str(form.get("side", "")).lower())
        if side is None:
            raise TicketError("choose buy or sell")
        entry = _dec(form.get("limit_price"), "limit price")
        stop = _dec(
            form.get("stop_price"), "stop price"
        )  # a stop is required: there is no way around it
        target = _dec(form.get("target_price"), "target price", required=False)
        assert entry is not None and stop is not None
        if (side is Side.BUY and stop >= entry) or (side is Side.SELL and stop <= entry):
            raise TicketError("the stop must be on the losing side of the entry price")
        if target is not None and (
            (side is Side.BUY and target <= entry) or (side is Side.SELL and target >= entry)
        ):
            raise TicketError("the target must be on the winning side of the entry price")
        try:
            return Signal(
                instrument=spec.instrument,
                side=side,
                entry_type=OrderType.LIMIT,
                entry_price=entry,
                stop_price=stop,
                target_price=target,
                strategy_id=idea[0] if idea else STRATEGY_ID,
                strategy_version="1",
                reason=idea[1] if idea else "manual ticket",
                created_at=self._clock.now(),
            )
        except ValueError as exc:
            raise TicketError(str(exc)) from exc

    # ------------------------------------------------------------------ who can take it
    def _eligibility(self, account_id: str, key: str) -> str | None:
        """Why this account cannot take the order at all (``None`` when it can)."""
        try:
            account = self._registry.get(account_id)
        except AccountError:
            return "this account is not set up"
        if account.status.value == "disabled":
            return "this account is switched off"
        if account.status.value != "connected":
            return f"this account needs attention ({account.status.value.replace('_', ' ')})"
        handle = self._oms.handles.get(account_id)
        if handle is None:
            return "this account is not connected in this run (restart the bot to bring it online)"
        if self._connection is not None:
            state, detail = self._connection(account_id)
            if state == "login_needed":
                return f"the {account.broker} login has expired" + (
                    f" ({detail})" if detail else ""
                )
            if state == "reconnecting":
                return "the connection dropped and is retrying"
            if state == "new_orders_paused":
                return f"new orders are paused ({detail})" if detail else "new orders are paused"
        held = self._system.kill_holder.account_state(account_id)
        if (
            held is not KillSwitchState.ARMED
            or self._system.kill_holder.state is not KillSwitchState.ARMED
        ):
            return "trading is stopped here by the kill switch"
        if self._listing is not None:
            return self._listing(key, account_id)
        return None

    def accounts_for(self, instrument_key: str) -> list[dict[str, Any]]:
        """Every account with whether it can take this instrument right now (for the "Send to" checklist)."""
        out = []
        for account in self._registry.all():
            reason = self._eligibility(account.account_id, instrument_key)
            out.append(
                {
                    "account_id": account.account_id,
                    "display_name": account.display_name,
                    "color": account.color,
                    "mode": account.mode.value,
                    "eligible": reason is None,
                    "reason": reason,
                }
            )
        return out

    # ------------------------------------------------------------------ preview
    def preview(
        self,
        form: Mapping[str, Any],
        accounts: Sequence[str],
        *,
        user: str,
        idea: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        """``idea`` is ``(strategy id, reason)`` when the trade was not typed by a person."""
        if not accounts:
            raise TicketError("choose at least one account to send to")
        if len(set(accounts)) != len(accounts):
            raise TicketError("an account can appear once")
        for a in accounts:
            if a not in self._registry:
                raise TicketError(f"{a!r} is not one of your accounts")
        modes = {self._registry.get(a).mode for a in accounts}
        if len(modes) > 1:
            raise TicketError("LIVE and PAPER accounts can't be in the same trade")
        signal = self._signal(form, idea)
        key = signal.instrument.key
        rows: list[dict[str, Any]] = []
        total_risk = total_notional = Decimal(0)
        sendable = 0
        for account_id in accounts:
            account = self._registry.get(account_id)
            row: dict[str, Any] = {
                "account_id": account_id,
                "display_name": account.display_name,
                "mode": account.mode.value,
                "eligible": True,
                "would_send": False,
                "quantity": None,
                "risk_at_stop": None,
                "notional": None,
                "currency": self._system.base_currency,
                "fees": None,
                "reason": None,
                "plain": None,
            }
            blocked = self._eligibility(account_id, key)
            if blocked:
                row.update(eligible=False, reason=blocked)
                rows.append(row)
                continue
            try:
                decision = self._system.engine.preview(
                    signal, self._risk_context(signal, account_id)
                )
            except Exception as exc:  # building the context failed: this account is not checkable, so it is not sendable
                row.update(reason=f"the safety check could not run ({type(exc).__name__})")
                rows.append(row)
                continue
            if decision.sizing is not None:
                row["quantity"] = str(decision.sizing.quantity)
                row["risk_at_stop"] = str(decision.sizing.risk_at_stop.amount)
            if decision.preview_notional is not None:
                row["notional"] = str(decision.preview_notional.amount)
            if decision.shadow_would_approve:
                row["would_send"] = True
                sendable += 1
                total_risk += decision.sizing.risk_at_stop.amount if decision.sizing else Decimal(0)
                total_notional += (
                    decision.preview_notional.amount if decision.preview_notional else Decimal(0)
                )
            else:
                row["reason"] = decision.reason
                template = CHECKS.get(decision.rejected_by or "")
                row["plain"] = template[1] if template else None
                row["check"] = decision.rejected_by
            rows.append(row)
        ticket = _Ticket(
            f"TK-{secrets.token_hex(8)}",
            user,
            self._clock.now(),
            signal,
            [r["account_id"] for r in rows if r["would_send"]],
            live=Mode.LIVE in modes,
        )
        self._purge()
        if ticket.accounts:
            self._tickets[ticket.ticket_id] = ticket
        return {
            "ticket_id": ticket.ticket_id if ticket.accounts else None,
            "expires_in_seconds": int(TICKET_TTL.total_seconds()),
            "instrument": key,
            "side": signal.side.value,
            "mode": next(iter(modes)).value,
            "live": ticket.live,
            "accounts": rows,
            "send_to": ticket.accounts,
            "total_risk": str(total_risk),
            "total_notional": str(total_notional),
            "currency": self._system.base_currency,
            "warnings": self._warnings(signal, ticket.accounts, total_notional),
            "note": None if sendable else "Nothing here can be sent as it stands.",
        }

    def _warnings(
        self, signal: Signal, targets: Sequence[str], total_notional: Decimal
    ) -> list[str]:
        warnings: list[str] = []
        key = signal.instrument.key
        want_long = signal.side is Side.BUY
        for p in self._oms.positions():
            if p.instrument_key != key or p.quantity == 0 or p.adapter in targets:
                continue
            if (p.quantity > 0) != want_long:
                warnings.append(
                    f"{p.adapter} holds the opposite position in {key}. Trading both ways at once is a hedge that costs fees at two brokers."
                )
        for p in self._oms.positions():
            if (
                p.instrument_key == key
                and p.adapter in targets
                and (p.quantity > 0) != want_long
                and p.quantity != 0
            ):
                warnings.append(
                    f"{p.adapter} already holds the opposite position in {key}: this order would reduce or reverse it."
                )
        equity = self._portfolio_equity()  # total equity of every account, base currency
        if equity and total_notional * _HUNDRED / equity > MAX_IDEA_SHARE_PCT:
            warnings.append(
                f"This one idea would put about {total_notional * _HUNDRED / equity:.0f}% of your total equity to work."
            )
        return warnings

    def _purge(self) -> None:
        now = self._clock.now()
        for tid in [t for t, k in self._tickets.items() if now - k.created > TICKET_TTL]:
            del self._tickets[tid]

    # ------------------------------------------------------------------ send
    async def send(
        self,
        ticket_id: str,
        *,
        user: str,
        code: str | None,
        authorizer: ReArmAuthorizer,
        sequential: bool = False,
    ) -> dict[str, Any]:
        ticket = self._take(ticket_id, user)
        if ticket.live and not (code and authorizer.verify(user, code, self._clock.now())):
            raise TicketError("a LIVE order needs a fresh authenticator code")
        return await self._submit(ticket, sequential=sequential)

    async def send_from_desk(self, ticket_id: str, *, user: str) -> dict[str, Any]:
        """For the Hamza desk, where a person's arming stands in for a code per order.  Not reachable
        from any web route, and it refuses every ticket the desk did not build."""
        ticket = self._take(ticket_id, user)
        if ticket.signal.strategy_id != DESK_STRATEGY_ID:
            raise TicketError("only the desk's own trades can be sent without a code")
        return await self._submit(ticket)

    def _take(self, ticket_id: str, user: str) -> _Ticket:
        self._purge()
        ticket = self._tickets.pop(ticket_id, None)  # single use, whatever happens next
        if ticket is None:
            raise TicketError("that ticket has expired or was already used: preview it again")
        if ticket.user != user:
            raise TicketError("that ticket belongs to someone else")
        return ticket

    async def _submit(self, ticket: _Ticket, *, sequential: bool = False) -> dict[str, Any]:
        try:
            basket = await self._baskets.submit(
                ticket.signal,
                ticket.accounts,
                sequential=sequential,
                label=ticket.signal.reason[:80],
            )
        except BasketError as exc:
            raise TicketError(str(exc)) from exc
        return basket_view(basket)
