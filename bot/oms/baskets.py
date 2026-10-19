"""Baskets: one trade idea sent to several of the customer's accounts (Task 9, Phase 3).

A basket is a *parent record* with one *independent child order per account*.  Nothing about an order is shared:

* each leg gets its own Risk Engine decision (sized from that account's own equity), its own approval token bound to that account,
  its own client order id and its own protective stop (the OMS places it when the leg fills);
* a leg that is refused or fails is reported and **never rerouted** to another account or broker;
* legs go out in parallel by default (a slow account never delays another), or one after another in a chosen order;
* the basket record is written **before** any leg is sent, and again at every change, so a restart neither forgets a leg nor sends one twice.

Parent states: ``SUBMITTING`` and ``WORKING`` while legs are in flight, then ``ALL_FILLED``, ``PARTIAL`` (some filled, some not),
``NONE_FILLED`` or ``CANCELLED``.  A ``PARTIAL`` basket is protected first: every filled leg is checked for its stop and the customer
gets one plain alert saying what filled, what did not, and what is open now.
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any

from bot.core.enums import Mode, OrderStatus
from bot.core.ids import new_ulid
from bot.core.journal import EventType, NewEvent
from bot.core.orders import Order, Signal
from bot.oms.errors import OmsError
from bot.risk.alerts import Alert, AlertLevel
from bot.risk.decision import Decision

__all__ = [
    "Basket",
    "BasketError",
    "BasketManager",
    "BasketState",
    "Leg",
    "LegState",
]

_INDEX = "baskets.open"
_PREFIX = "basket."
_MAX_REMEMBERED = 200


class BasketError(Exception):
    """The basket as asked for cannot be sent (nothing was sent)."""


class LegState(StrEnum):
    PLANNED = "planned"  # written down, not yet sent
    SENT = "sent"  # handed to the OMS; its order status says the rest
    REFUSED = "refused"  # the Risk Engine or the OMS said no (the reason is on the leg)
    FAILED = "failed"  # an error before the order existed
    NOT_SENT = "not_sent"  # never sent (a restart, or the basket was cancelled first); will not be sent later


class BasketState(StrEnum):
    SUBMITTING = "submitting"
    WORKING = "working"
    ALL_FILLED = "all_filled"
    PARTIAL = "partial"
    NONE_FILLED = "none_filled"
    CANCELLED = "cancelled"

    @property
    def is_final(self) -> bool:
        return self in (
            BasketState.ALL_FILLED,
            BasketState.PARTIAL,
            BasketState.NONE_FILLED,
            BasketState.CANCELLED,
        )


@dataclass
class Leg:
    account_id: str
    state: LegState = LegState.PLANNED
    client_order_id: str | None = None
    reason: str | None = None  # plain words for a refused, failed or unsent leg
    quantity: str | None = None  # as sized for this account
    risk_amount: str | None = None  # base-currency loss at the stop
    # derived from the OMS order each time (never trusted from the record alone)
    order_status: str | None = None
    filled_quantity: str = "0"

    @property
    def filled(self) -> bool:
        return self.order_status == OrderStatus.FILLED.value

    @property
    def has_fill(self) -> bool:
        return Decimal(self.filled_quantity) > 0

    @property
    def settled(self) -> bool:
        """Nothing more can happen on this leg."""
        if self.state in (LegState.REFUSED, LegState.FAILED, LegState.NOT_SENT):
            return True
        if self.state is LegState.SENT:
            return self.order_status in {
                OrderStatus.FILLED.value,
                OrderStatus.CANCELLED.value,
                OrderStatus.REJECTED.value,
                OrderStatus.EXPIRED.value,
            }
        return False


@dataclass
class Basket:
    basket_id: str
    created_at: datetime
    instrument_key: str
    side: str
    mode: str
    label: str
    legs: list[Leg] = field(default_factory=list)
    sequential: bool = False
    cancelled: bool = False
    submitted: bool = False  # every leg has been dealt with by the submit pass
    notified: bool = False  # the one end-of-basket alert has been sent

    @property
    def state(self) -> BasketState:
        if not self.submitted:
            return BasketState.SUBMITTING
        if not all(leg.settled for leg in self.legs):
            return BasketState.WORKING
        filled = sum(1 for leg in self.legs if leg.filled)
        if self.cancelled and filled == 0:
            return BasketState.CANCELLED
        if filled == len(self.legs):
            return BasketState.ALL_FILLED
        if any(leg.has_fill for leg in self.legs):
            return BasketState.PARTIAL
        return BasketState.NONE_FILLED

    def to_dict(self) -> dict[str, Any]:
        data = dataclasses.asdict(self)
        data["created_at"] = self.created_at.isoformat()
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Basket:
        legs = [Leg(**{**leg, "state": LegState(leg["state"])}) for leg in raw["legs"]]
        return cls(**{**raw, "legs": legs, "created_at": datetime.fromisoformat(raw["created_at"])})

    # ------------------------------------------------------------------ plain words
    def summary(self) -> str:
        """What happened, in words for the customer: what filled, what did not and why."""
        done = [leg for leg in self.legs if leg.has_fill]
        full = [leg for leg in self.legs if leg.filled]
        problems = [leg for leg in self.legs if not leg.has_fill and leg.settled]
        working = [leg for leg in self.legs if not leg.settled]
        parts = [f"{self.side} {self.instrument_key} across {len(self.legs)} account(s):"]
        if full:
            parts.append(f"filled at {', '.join(leg.account_id for leg in full)}.")
        partial = [leg for leg in done if not leg.filled]
        if partial:
            parts.append(f"partly filled at {', '.join(leg.account_id for leg in partial)}.")
        for leg in problems:
            parts.append(
                f"{leg.account_id}: not filled ({leg.reason or leg.order_status or 'no fill'})."
            )
        if working:
            parts.append(f"still working at {', '.join(leg.account_id for leg in working)}.")
        if done and problems:
            parts.append(
                "Each filled account has its own protective stop. Nothing was moved to another account."
            )
        return " ".join(parts)


# (signal, account id, basket id, size weight) -> the Risk Engine's decision for that one account
Evaluate = Callable[[Signal, str, str, Decimal], Decision]


class BasketManager:
    def __init__(
        self,
        oms: Any,  # OrderManager (typed loosely to avoid an import cycle with the manager)
        *,
        evaluate: Evaluate,
        mode_of: Callable[[str], Mode],
        now: Callable[[], datetime],
        per_account_timeout: timedelta = timedelta(seconds=20),
    ) -> None:
        self._oms = oms
        self._evaluate = evaluate
        self._mode_of = mode_of
        self._now = now
        # asyncio timeouts are seconds; a time budget is not money, so this is outside the no-float rule
        self._timeout = per_account_timeout.total_seconds()
        self._baskets: dict[str, Basket] = {}

    # ------------------------------------------------------------------ persistence (write-ahead)
    def _save(self, basket: Basket) -> None:
        self._baskets[basket.basket_id] = basket
        self._oms.journal.put_state(_PREFIX + basket.basket_id, basket.to_dict())
        open_ids = [
            b.basket_id for b in self._baskets.values() if not (b.state.is_final and b.notified)
        ]
        self._oms.journal.put_state(_INDEX, {"ids": open_ids[-_MAX_REMEMBERED:]})

    def _event(self, basket: Basket, what: str, account: str | None = None, **details: Any) -> None:
        self._oms.journal.append(
            NewEvent(
                event_type=EventType.SYSTEM,
                entity_type="basket",
                entity_id=basket.basket_id,
                account_id=account,
                basket_id=basket.basket_id,
                payload={"what": what, **details},
            )
        )

    def get(self, basket_id: str) -> Basket | None:
        basket = self._baskets.get(basket_id)
        if basket is not None:
            self._derive(basket)
        return basket

    def recent(self) -> list[Basket]:
        for basket in self._baskets.values():
            self._derive(basket)
        return sorted(self._baskets.values(), key=lambda b: b.created_at, reverse=True)

    # ------------------------------------------------------------------ sending
    async def submit(
        self,
        signal: Signal,
        account_ids: Sequence[str],
        *,
        sequential: bool = False,
        label: str = "",
        weights: Mapping[str, Decimal] | None = None,
    ) -> Basket:
        """Send ``signal`` to each account as an independent order.  Raises :class:`BasketError` (and sends nothing) when the
        basket itself is not allowed: no accounts, a repeated account, or LIVE and PAPER together."""
        accounts = list(account_ids)
        if not accounts:
            raise BasketError("choose at least one account to send to")
        if len(set(accounts)) != len(accounts):
            raise BasketError("an account can appear once in a basket")
        unknown = [a for a in accounts if a not in self._oms.handles]
        if unknown:
            raise BasketError(f"unknown account(s): {', '.join(unknown)}")
        modes = {self._mode_of(a) for a in accounts}
        if len(modes) > 1:
            raise BasketError("LIVE and PAPER accounts can't be in the same basket")
        basket = Basket(
            basket_id=f"BK-{new_ulid()}",
            created_at=self._now(),
            instrument_key=signal.instrument.key,
            side=signal.side.value,
            mode=modes.pop().value,
            label=label or signal.strategy_id,
            legs=[Leg(account_id=a) for a in accounts],
            sequential=sequential,
        )
        self._save(basket)  # written before anything is sent
        self._event(basket, "planned", accounts=accounts, sequential=sequential)
        share = dict(weights or {})
        if sequential:
            for leg in basket.legs:
                await self._send_leg(basket, leg, signal, share.get(leg.account_id, Decimal(1)))
        else:
            await asyncio.gather(
                *(
                    self._send_leg(basket, leg, signal, share.get(leg.account_id, Decimal(1)))
                    for leg in basket.legs
                )
            )
        basket.submitted = True
        self._derive(basket)
        self._save(basket)
        self._event(basket, "submitted", state=basket.state.value)
        refused = [leg for leg in basket.legs if leg.state in (LegState.REFUSED, LegState.FAILED)]
        if refused:
            self._alert(
                AlertLevel.WARNING,
                "basket.leg_refused",
                f"{basket.instrument_key}: sent to {len(basket.legs) - len(refused)} of "
                f"{len(basket.legs)} account(s). "
                + " ".join(f"{leg.account_id}: {leg.reason}." for leg in refused),
                basket,
            )
        return basket

    async def _send_leg(self, basket: Basket, leg: Leg, signal: Signal, weight: Decimal) -> None:
        account = leg.account_id
        try:
            decision = self._evaluate(
                signal, account, basket.basket_id, weight
            )  # in-process; no thread
        except Exception as exc:  # the evaluation itself broke: this leg is not sent
            leg.state, leg.reason = (
                LegState.FAILED,
                f"the safety check could not run ({type(exc).__name__})",
            )
            self._save(basket)
            self._event(basket, "leg_failed", account, reason=leg.reason)
            return
        approved = decision.approved_order
        if not decision.approved or approved is None:
            leg.state, leg.reason = LegState.REFUSED, decision.reason
            self._save(basket)
            self._event(
                basket,
                "leg_refused",
                account,
                reason=decision.reason,
                rejected_by=decision.rejected_by,
            )
            return
        leg.client_order_id = approved.request.client_order_id
        leg.quantity = str(approved.request.quantity)
        leg.risk_amount = str(approved.risk_amount.amount) if approved.risk_amount else None
        self._save(basket)  # the leg's order id is on record before the order exists
        try:
            await asyncio.wait_for(self._oms.submit(approved, adapter=account), self._timeout)
            leg.state = LegState.SENT
        except TimeoutError:
            # No answer yet. The order may exist, so it is NEVER sent again: the OMS resolves an unknown outcome by asking the broker.
            leg.state = LegState.SENT
            leg.reason = "no answer from the broker yet; the order is being checked, not re-sent"
        except OmsError as exc:
            leg.state, leg.reason = LegState.REFUSED, str(exc)
        except Exception as exc:
            leg.state, leg.reason = LegState.FAILED, f"{type(exc).__name__}: {exc}"
        self._save(basket)
        self._event(
            basket,
            f"leg_{leg.state.value}",
            account,
            client_order_id=leg.client_order_id,
            reason=leg.reason,
        )

    # ------------------------------------------------------------------ following the legs
    def _derive(self, basket: Basket) -> None:
        for leg in basket.legs:
            if leg.client_order_id is None or leg.state is not LegState.SENT:
                continue
            order: Order | None = self._oms.get_order(leg.client_order_id)
            if order is None:
                continue
            leg.order_status = order.status.value
            leg.filled_quantity = str(order.filled_quantity)

    async def refresh(self) -> list[Basket]:
        """Follow every open basket: update from the OMS, check that each filled leg has its stop, and send the one end-of-basket
        alert.  Safe to call often; the OMS maintenance loop does."""
        changed: list[Basket] = []
        for basket in list(self._baskets.values()):
            if basket.notified:
                continue
            before = basket.state
            self._derive(basket)
            await self._protect_first(basket)
            if basket.state.is_final and not basket.notified:
                basket.notified = True
                self._announce(basket)
            if basket.state is not before or basket.notified:
                self._save(basket)
                changed.append(basket)
        return changed

    async def _protect_first(self, basket: Basket) -> None:
        """A leg that has filled must have its protective stop: if it does not, say so and have the OMS place it now."""
        for leg in basket.legs:
            if not leg.has_fill or leg.client_order_id is None:
                continue
            key = basket.instrument_key
            if self._oms.store.protection(leg.account_id, key) is None and self._oms.store.position(
                leg.account_id, key
            ):
                self._alert(
                    AlertLevel.CRITICAL,
                    "basket.unprotected_leg",
                    f"{leg.account_id}: {key} filled but has no protective stop yet; placing it now.",
                    basket,
                )
                try:
                    await self._oms.protection.sync(leg.account_id, key)
                except (
                    Exception
                ) as exc:  # the watchdog keeps trying; the alert above already told the customer
                    self._event(
                        basket,
                        "protect_failed",
                        leg.account_id,
                        error=f"{type(exc).__name__}: {exc}",
                    )

    def _announce(self, basket: Basket) -> None:
        level = AlertLevel.INFO if basket.state is BasketState.ALL_FILLED else AlertLevel.WARNING
        self._alert(level, f"basket.{basket.state.value}", basket.summary(), basket)
        self._event(basket, "finished", state=basket.state.value, summary=basket.summary())

    def _alert(self, level: AlertLevel, code: str, message: str, basket: Basket) -> None:
        self._oms.alerts.emit(
            Alert(level, code, message, self._now(), {"basket_id": basket.basket_id})
        )

    # ------------------------------------------------------------------ cancelling
    async def cancel(self, basket_id: str) -> Basket:
        """Cancel what is still working. Legs that already filled stay filled (and stay protected); legs never sent are never sent."""
        basket = self._baskets.get(basket_id)
        if basket is None:
            raise BasketError(f"unknown basket {basket_id}")
        basket.cancelled = True
        for leg in basket.legs:
            if leg.state is LegState.PLANNED:
                leg.state, leg.reason = LegState.NOT_SENT, "cancelled before it was sent"
            elif leg.state is LegState.SENT and leg.client_order_id and not leg.settled:
                try:
                    await self._oms.cancel(leg.client_order_id)
                except OmsError as exc:
                    leg.reason = f"could not cancel: {exc}"
        self._derive(basket)
        self._save(basket)
        self._event(basket, "cancelled")
        return basket

    # ------------------------------------------------------------------ after a restart
    def recover(self) -> list[Basket]:
        """Load the baskets that were open at shutdown. A leg that was only planned is NEVER sent now (its approval is gone and the
        OMS recovery rejects approved-but-unsent orders); a leg whose order exists is followed as usual."""
        found = self._oms.journal.get_state(_INDEX)
        recovered: list[Basket] = []
        for basket_id in found[0].get("ids", []) if found else []:
            raw = self._oms.journal.get_state(_PREFIX + basket_id)
            if raw is None:
                continue
            basket = Basket.from_dict(raw[0])
            for leg in basket.legs:
                if leg.state is LegState.PLANNED:
                    exists = (
                        leg.client_order_id and self._oms.get_order(leg.client_order_id) is not None
                    )
                    leg.state = LegState.SENT if exists else LegState.NOT_SENT
                    if not exists:
                        leg.reason = "the bot restarted before this order was sent; it was not sent"
            basket.submitted = True
            self._derive(basket)
            self._baskets[basket.basket_id] = basket
            recovered.append(basket)
        return recovered
