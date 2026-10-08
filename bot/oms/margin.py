"""Margin monitor (SPEC §8.3 in-trade): at CRITICAL margin usage, reduce the largest-risk position
first.

The Risk Engine already blocks new entries at the WARNING level (``margin_level`` in its pre-trade
checks).  This monitor is the other half: it runs on every account refresh and, while an adapter's
margin usage is at or above ``margin_critical_pct``, closes that adapter's position with the
largest risk at its stop (``bot.risk.margin.reduce_actions``), one position at a time:

* the exit goes through the normal exit path (``OrderManager.exit_position``), so the Risk
  Engine approves it and the market rules and slicing apply; nothing here sends an order itself;
* after a reduction the monitor waits ``settle`` before the next one, so the broker's margin
  figure can reflect the close;
* an instrument that already has a working exit is skipped (no duplicate closes);
* every step raises an alert: CRITICAL when the level is reached and each time a position is
  reduced, and when nothing can be reduced (the customer has to act).

Limits that cannot be loaded leave everything as it is and raise an alert: the Risk Engine refuses
new entries in that state, and closing positions on a guess is not failing closed.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from bot.core.enums import OrderStatus, ProductType
from bot.core.money import Money
from bot.core.orders import AccountSummary, Position
from bot.risk.alerts import AlertLevel
from bot.risk.context import BookPosition
from bot.risk.margin import MarginLevel, margin_level, margin_usage_pct, reduce_actions

if TYPE_CHECKING:
    from bot.oms.manager import OrderManager

__all__ = ["MarginMonitor"]

_WORKING = (OrderStatus.SUBMITTING, OrderStatus.ACKNOWLEDGED, OrderStatus.PARTIALLY_FILLED)


class MarginMonitor:
    def __init__(self, oms: OrderManager, *, settle: timedelta = timedelta(seconds=60)) -> None:
        self.oms = oms
        self.settle = settle
        self.levels: dict[str, MarginLevel] = {}
        self._last_reduction: dict[str, datetime] = {}

    async def check(self, adapter: str, account: AccountSummary) -> str | None:
        """Evaluate one adapter's account; returns the key it started to close, if any."""
        oms = self.oms
        try:
            limits = oms.risk.effective_limits()
        except Exception as exc:  # unusable limits: the Risk Engine already refuses entries
            oms.alert(
                AlertLevel.CRITICAL,
                "oms.margin_unchecked",
                f"{adapter}: margin not checked, risk limits unusable ({type(exc).__name__})",
            )
            return None
        level = margin_level(account, limits)
        previous = self.levels.get(adapter, MarginLevel.NORMAL)
        self.levels[adapter] = level
        usage = margin_usage_pct(account)
        if level is not previous and level is not MarginLevel.CRITICAL:
            oms.alert(
                AlertLevel.WARNING if level is MarginLevel.WARNING else AlertLevel.INFO,
                f"oms.margin_{level.value}",
                f"{adapter}: margin usage {usage:.1f}% ({level.value})",
            )
        if level is not MarginLevel.CRITICAL:
            return None
        now = oms.clock.now()
        if previous is not MarginLevel.CRITICAL:
            oms.alert(
                AlertLevel.CRITICAL,
                "oms.margin_critical",
                f"{adapter}: margin usage {usage:.1f}% is at or above "
                f"{limits.margin_critical_pct}%: reducing the largest-risk position first",
            )
        last = self._last_reduction.get(adapter)
        if last is not None and now - last < self.settle:
            return None  # give the broker time to reflect the previous reduction
        busy = self._keys_with_working_exit(adapter)
        for action in self._ranked(adapter):
            if action.instrument_key in busy:
                continue
            spread = oms.spreads.leg_of(adapter, action.instrument_key)
            if spread is not None and spread.group_id in oms.spreads._inflight:
                continue  # being opened or closed right now
            self._last_reduction[adapter] = now
            oms.alert(
                AlertLevel.CRITICAL,
                "oms.margin_reduce",
                f"{adapter}: closing {action.instrument_key} (risk {action.risk.amount:.2f} "
                f"{action.risk.currency}) because margin usage is {usage:.1f}%",
            )
            if spread is not None:  # a spread is closed as a pair, short leg first (BUG-048)
                await oms.spreads.close(spread.group_id, f"critical margin usage {usage:.1f}%")
                return action.instrument_key
            order = await oms.exit_position(
                adapter, action.instrument_key, reason=f"critical margin usage {usage:.1f}%"
            )
            if order is not None:
                return action.instrument_key
            # refused (the exit path has alerted why): try the next one at the next refresh
            return None
        if not busy:
            oms.alert(
                AlertLevel.CRITICAL,
                "oms.margin_nothing_to_reduce",
                f"{adapter}: margin usage {usage:.1f}% is critical and the bot holds no position "
                "it can reduce; check the account at the broker",
            )
        return None

    def _keys_with_working_exit(self, adapter: str) -> set[str]:
        keys: set[str] = set()
        for kind in ("exit", "flatten"):
            for meta, order in self.oms.store.orders_of_kind(kind, adapter):
                if order.status in _WORKING:
                    keys.add(meta.instrument_key)
        return keys

    def _ranked(self, adapter: str) -> list[_Action]:
        """This adapter's positions, largest risk at the stop first (in the base currency)."""
        oms = self.oms
        base = oms.base_currency
        book: list[BookPosition] = []
        unknown: list[_Action] = []
        now = oms.clock.now()
        for p in oms.positions(adapter):
            if p.quantity == 0:
                continue
            spec = oms.spec_for(p.instrument_key)
            if spec is None:
                continue
            quote = oms.quotes.get(p.instrument_key)
            mark = (quote.reference_price if quote is not None else None) or p.avg_price
            protection = oms.store.protection(adapter, p.instrument_key)
            item = BookPosition(
                adapter=adapter,
                position=Position(
                    instrument=spec.instrument,
                    quantity=p.quantity,
                    avg_price=p.avg_price,
                    mark_price=mark,
                    product=ProductType(p.product),
                    updated_at=now,
                ),
                spec=spec,
                mark_price=mark,
                strategy_id=p.strategy_id or None,
                stop_price=protection.stop_price if protection else None,
            )
            if spec.instrument.currency == base or oms.fx is not None:
                book.append(item)
            else:
                unknown.append(_Action(p.instrument_key, Money(amount=Decimal(0), currency=base)))
        return _reduce(book, oms, base) + sorted(unknown, key=lambda a: a.instrument_key)


class _Action:
    __slots__ = ("instrument_key", "risk")

    def __init__(self, instrument_key: str, risk: Money) -> None:
        self.instrument_key, self.risk = instrument_key, risk


class _SameCurrency:
    """FX for a book held entirely in the base currency (no conversion needed)."""

    def __init__(self, base: str) -> None:
        self.base = base

    def convert(self, money: Money, to: str) -> Money:
        if money.currency != to:
            raise ValueError(f"no FX service to convert {money.currency} to {to}")
        return money


def _reduce(book: list[BookPosition], oms: OrderManager, base: str) -> list[_Action]:
    fx = oms.fx if oms.fx is not None else _SameCurrency(base)
    return [_Action(a.instrument_key, a.risk) for a in reduce_actions(book, fx, base)]  # type: ignore[arg-type]
