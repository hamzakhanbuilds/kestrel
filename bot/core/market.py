"""Market-data value objects: ``Quote`` and ``Bar``.

Both carry ``exchange_ts`` (when the venue produced the data) and ``receive_ts`` (when we got
it), always in UTC, so the freshness guard can tell stale data from slow networks (bug class #12).
Prices may be negative where an instrument allows it (bug class #23); whether a price is
*acceptable for an order* is decided by the market rules, not by these containers.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Self

from pydantic import BaseModel, ConfigDict, model_validator

from bot.core.enums import Timeframe
from bot.core.types import Dec, NonNegDec, UtcDatetime

__all__ = ["Bar", "Quote"]


class Quote(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    instrument_key: str
    bid: Dec | None = None
    ask: Dec | None = None
    last: Dec | None = None
    bid_size: NonNegDec | None = None
    ask_size: NonNegDec | None = None
    last_size: NonNegDec | None = None
    volume: NonNegDec | None = None
    exchange_ts: UtcDatetime
    receive_ts: UtcDatetime

    @model_validator(mode="after")
    def _has_price(self) -> Self:
        if self.bid is None and self.ask is None and self.last is None:
            raise ValueError("a quote needs at least one of bid, ask or last")
        return self

    @property
    def mid(self) -> Decimal | None:
        if self.bid is not None and self.ask is not None:
            return (self.bid + self.ask) / 2
        return None

    @property
    def is_crossed(self) -> bool:
        return self.bid is not None and self.ask is not None and self.bid > self.ask

    @property
    def reference_price(self) -> Decimal | None:
        """Best single price for checks: last trade, else mid, else whichever side exists."""
        if self.last is not None:
            return self.last
        if self.mid is not None:
            return self.mid
        return self.bid if self.bid is not None else self.ask


class Bar(BaseModel):
    """An OHLCV bar.  ``exchange_ts`` is the bar's *open* time; it is complete at ``end_ts``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    instrument_key: str
    timeframe: Timeframe
    open: Dec
    high: Dec
    low: Dec
    close: Dec
    volume: NonNegDec = Decimal(0)
    exchange_ts: UtcDatetime
    receive_ts: UtcDatetime

    @model_validator(mode="after")
    def _ohlc_consistent(self) -> Self:
        if self.low > self.high:
            raise ValueError("bar low exceeds high")
        if not (self.low <= self.open <= self.high and self.low <= self.close <= self.high):
            raise ValueError("bar open/close outside the low-high range")
        return self

    @property
    def end_ts(self) -> datetime:
        """When the bar is complete.  Signals computed from this bar may not act before this."""
        return self.exchange_ts + self.timeframe.duration
