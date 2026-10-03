"""Corporate actions (bug class #20): splits, bonuses, dividends, rights.

An unadjusted split can look like a 50% crash: it would trigger stops, corrupt indicators and
break position sizing.  This module (a) back-adjusts history, (b) adjusts stops and position
quantities, and (c) emits events so the OMS/Risk Engine can react and alert.

Conventions (``ratio_new`` : ``ratio_old``): a 2-for-1 split is new=2, old=1; a 1:1 bonus is
new=1, old=1 (one extra share for every share held).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Self

from pydantic import BaseModel, ConfigDict, model_validator

from bot.core.market import Bar
from bot.core.types import NonNegDec, PosDec, UtcDatetime

__all__ = [
    "ActionType",
    "CorporateAction",
    "CorporateActionEvent",
    "CorporateActionMonitor",
    "adjust_bars",
    "adjust_position_quantity",
    "adjust_stop",
]


class ActionType(StrEnum):
    SPLIT = "split"
    BONUS = "bonus"
    DIVIDEND = "dividend"
    RIGHTS = "rights"


class CorporateAction(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    instrument_key: str
    action_type: ActionType
    ex_date: date  # exchange-local date
    effective_ts: UtcDatetime  # first moment the market trades ex-entitlement (UTC)
    ratio_new: PosDec | None = None
    ratio_old: PosDec | None = None
    cash_amount: NonNegDec | None = None  # dividends: per share
    # RIGHTS need the theoretical ex-rights price factor; supply it explicitly.
    price_factor_override: PosDec | None = None
    source: str | None = None

    @model_validator(mode="after")
    def _needs(self) -> Self:
        if self.action_type in (ActionType.SPLIT, ActionType.BONUS) and not (
            self.ratio_new and self.ratio_old
        ):
            raise ValueError(f"{self.action_type} needs ratio_new and ratio_old")
        if self.action_type is ActionType.DIVIDEND and self.cash_amount is None:
            raise ValueError("dividend needs cash_amount")
        if self.action_type is ActionType.RIGHTS and self.price_factor_override is None:
            raise ValueError("rights need price_factor_override (theoretical ex-rights factor)")
        return self

    @property
    def quantity_factor(self) -> Decimal:
        """Multiplier applied to held quantities."""
        if self.action_type is ActionType.SPLIT:
            assert self.ratio_new and self.ratio_old
            return self.ratio_new / self.ratio_old
        if self.action_type is ActionType.BONUS:
            assert self.ratio_new and self.ratio_old
            return (self.ratio_old + self.ratio_new) / self.ratio_old
        return Decimal(1)

    def price_factor(self, prev_close: Decimal | None = None) -> Decimal:
        """Multiplier applied to *pre-ex-date* prices."""
        if self.price_factor_override is not None:
            return self.price_factor_override
        if self.action_type in (ActionType.SPLIT, ActionType.BONUS):
            return Decimal(1) / self.quantity_factor
        if prev_close is None or prev_close <= 0:
            raise ValueError("a dividend adjustment needs the previous close")
        assert self.cash_amount is not None
        if self.cash_amount >= prev_close:
            raise ValueError("dividend is not smaller than the previous close; check the data")
        return (prev_close - self.cash_amount) / prev_close


def adjust_bars(bars: Sequence[Bar], actions: Iterable[CorporateAction]) -> list[Bar]:
    """Back-adjust bars that precede each action's ``effective_ts`` (oldest action first).

    Prices are multiplied by the action's price factor; volume by the quantity factor for
    splits/bonuses (so dollar volume is preserved).  The input is not modified.
    """
    result = sorted(bars, key=lambda b: b.exchange_ts)
    relevant = sorted(
        (a for a in actions if result and a.instrument_key == result[0].instrument_key),
        key=lambda a: a.effective_ts,
    )
    for action in relevant:
        before = [b for b in result if b.exchange_ts < action.effective_ts]
        prev_close = before[-1].close if before else None
        if not before:
            continue
        price_factor = action.price_factor(prev_close)
        volume_factor = action.quantity_factor
        adjusted: list[Bar] = []
        for bar in result:
            if bar.exchange_ts < action.effective_ts:
                adjusted.append(
                    bar.model_copy(
                        update={
                            "open": bar.open * price_factor,
                            "high": bar.high * price_factor,
                            "low": bar.low * price_factor,
                            "close": bar.close * price_factor,
                            "volume": bar.volume * volume_factor,
                        }
                    )
                )
            else:
                adjusted.append(bar)
        result = adjusted
    return result


def adjust_stop(
    stop_price: Decimal, action: CorporateAction, prev_close: Decimal | None = None
) -> Decimal:
    """A resting stop must move with the price scale, or the split itself would trigger it."""
    return stop_price * action.price_factor(prev_close)


def adjust_position_quantity(quantity: Decimal, action: CorporateAction) -> Decimal:
    return quantity * action.quantity_factor


@dataclass(frozen=True)
class CorporateActionEvent:
    action: CorporateAction
    detail: str


class CorporateActionMonitor:
    """Delivers newly effective actions to subscribers exactly once."""

    def __init__(self) -> None:
        self._subscribers: list[Callable[[CorporateActionEvent], None]] = []
        self._seen: set[tuple[str, str, date]] = set()

    def subscribe(self, callback: Callable[[CorporateActionEvent], None]) -> None:
        self._subscribers.append(callback)

    def process(self, actions: Iterable[CorporateAction]) -> list[CorporateActionEvent]:
        events: list[CorporateActionEvent] = []
        for action in actions:
            key = (action.instrument_key, action.action_type.value, action.ex_date)
            if key in self._seen:
                continue
            self._seen.add(key)
            event = CorporateActionEvent(
                action,
                f"{action.action_type.value} on {action.instrument_key} ex {action.ex_date}: "
                "adjust stops, quantities and history",
            )
            events.append(event)
            for callback in self._subscribers:
                callback(event)
        return events
