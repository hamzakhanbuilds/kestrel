"""Margin monitor (SPEC §8.3 in-trade): warning blocks new entries; critical asks to reduce the
largest-risk positions first."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from bot.core.money import Money
from bot.core.orders import AccountSummary
from bot.data.fx import FXService
from bot.risk.context import BookPosition
from bot.risk.limits import RiskLimits

__all__ = ["MarginLevel", "ReduceAction", "margin_level", "margin_usage_pct", "reduce_actions"]

_HUNDRED = Decimal(100)


class MarginLevel(StrEnum):
    NORMAL = "normal"
    WARNING = "warning"
    CRITICAL = "critical"


def margin_usage_pct(account: AccountSummary) -> Decimal:
    used, available = account.margin_used.amount, account.margin_available.amount
    total = used + available
    if total <= 0:
        return _HUNDRED if used > 0 else Decimal(0)
    return used / total * _HUNDRED


def margin_level(account: AccountSummary, limits: RiskLimits) -> MarginLevel:
    usage = margin_usage_pct(account)
    if usage >= limits.margin_critical_pct:
        return MarginLevel.CRITICAL
    if usage >= limits.margin_warning_pct:
        return MarginLevel.WARNING
    return MarginLevel.NORMAL


@dataclass(frozen=True)
class ReduceAction:
    adapter: str
    instrument_key: str
    quantity: Decimal  # absolute quantity to close
    risk: Money  # base-currency loss at stop (full notional when no stop is known)
    reason: str


def _position_risk(item: BookPosition, fx: FXService, base: str) -> Money:
    qty = abs(item.position.quantity)
    spec = item.spec
    if item.stop_price is not None:
        per_unit = abs(item.mark_price - item.stop_price)
        reason_price = per_unit
    else:
        reason_price = abs(item.mark_price)  # unknown stop: treat the whole notional as at risk
    local = Money(
        amount=qty * reason_price * spec.multiplier / spec.price_divisor,
        currency=spec.instrument.currency,
    )
    return fx.convert(local, base)


def reduce_actions(book: Iterable[BookPosition], fx: FXService, base: str) -> list[ReduceAction]:
    """Positions to close at critical margin, largest risk first (ties: largest notional)."""
    actions = [
        ReduceAction(
            item.adapter,
            item.key,
            abs(item.position.quantity),
            _position_risk(item, fx, base),
            "critical margin usage: reduce largest risk first",
        )
        for item in book
        if item.position.quantity != 0
    ]
    return sorted(actions, key=lambda a: (-a.risk.amount, a.instrument_key))
