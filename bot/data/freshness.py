"""Stale-data guard (bug class #12): stale quotes make an instrument untradeable.

Staleness is judged against *both* timestamps every quote carries: a quote is stale when either
its exchange timestamp or its receive timestamp is older than the threshold (default 5 s
intraday, overridable per exchange).  A quote time-stamped in the future (clock skew or a bad
feed) is also rejected.  An instrument with no quote at all is untradeable.  Trading resumes as
soon as a fresh quote arrives; nothing needs to be reset by hand.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum

from bot.core.config import MarketDataConfig
from bot.core.market import Quote

__all__ = ["FreshnessGuard", "FreshnessResult", "FreshnessStatus", "seconds_to_timedelta"]


def seconds_to_timedelta(seconds: Decimal) -> timedelta:
    """Exact Decimal seconds -> timedelta (microsecond precision, no floats)."""
    return timedelta(microseconds=int(seconds * 1_000_000))


class FreshnessStatus(StrEnum):
    FRESH = "fresh"
    STALE = "stale"
    FUTURE = "future_timestamp"
    NO_DATA = "no_data"


@dataclass(frozen=True)
class FreshnessResult:
    instrument_key: str
    status: FreshnessStatus
    age: timedelta | None
    limit: timedelta
    detail: str

    @property
    def tradeable(self) -> bool:
        return self.status is FreshnessStatus.FRESH


class FreshnessGuard:
    def __init__(
        self,
        max_age: timedelta = timedelta(seconds=5),
        *,
        future_tolerance: timedelta = timedelta(seconds=2),
        exchange_overrides: Mapping[str, timedelta] | None = None,
    ) -> None:
        self._max_age = max_age
        self._future_tolerance = future_tolerance
        self._overrides = {k.upper(): v for k, v in (exchange_overrides or {}).items()}
        self._last: dict[str, Quote] = {}

    @classmethod
    def from_config(cls, config: MarketDataConfig) -> FreshnessGuard:
        return cls(
            seconds_to_timedelta(config.stale_quote_seconds),
            future_tolerance=seconds_to_timedelta(config.future_quote_tolerance_seconds),
            exchange_overrides={
                k: seconds_to_timedelta(v) for k, v in config.stale_quote_overrides.items()
            },
        )

    def limit_for(self, exchange: str | None) -> timedelta:
        return self._overrides.get(exchange.upper(), self._max_age) if exchange else self._max_age

    def evaluate(self, quote: Quote, now: datetime, exchange: str | None = None) -> FreshnessResult:
        """Judge a single quote at ``now`` (UTC-aware)."""
        limit = self.limit_for(exchange)
        key = quote.instrument_key
        if quote.exchange_ts - now > self._future_tolerance or (
            quote.receive_ts - now > self._future_tolerance
        ):
            return FreshnessResult(
                key, FreshnessStatus.FUTURE, None, limit, "quote is time-stamped in the future"
            )
        age = max(now - quote.exchange_ts, now - quote.receive_ts)
        if age > limit:
            return FreshnessResult(
                key, FreshnessStatus.STALE, age, limit, f"quote is {age} old (limit {limit})"
            )
        return FreshnessResult(key, FreshnessStatus.FRESH, age, limit, "fresh")

    # ------------------------------------------------------------------ stateful tracking
    def on_quote(self, quote: Quote) -> None:
        """Record the latest quote seen for an instrument (older ones are ignored)."""
        previous = self._last.get(quote.instrument_key)
        if previous is None or quote.exchange_ts >= previous.exchange_ts:
            self._last[quote.instrument_key] = quote

    def check(
        self, instrument_key: str, now: datetime, exchange: str | None = None
    ) -> FreshnessResult:
        """Is ``instrument_key`` tradeable right now, given the last quote we received?"""
        quote = self._last.get(instrument_key)
        if quote is None:
            return FreshnessResult(
                instrument_key,
                FreshnessStatus.NO_DATA,
                None,
                self.limit_for(exchange),
                "no quote received yet",
            )
        return self.evaluate(quote, now, exchange)

    def is_tradeable(self, instrument_key: str, now: datetime, exchange: str | None = None) -> bool:
        return self.check(instrument_key, now, exchange).tradeable

    def untradeable(self, now: datetime) -> list[FreshnessResult]:
        """Every tracked instrument that is currently not fresh."""
        results = (self.check(key, now) for key in self._last)
        return [r for r in results if not r.tradeable]
