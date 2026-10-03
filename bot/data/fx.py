"""FX service: the only sanctioned way to change currency (bug class #19).

``Money`` refuses cross-currency arithmetic; conversion happens here with a *sourced, timestamped*
rate.  Rates older than the staleness limit are treated like stale quotes: conversion raises
rather than silently using an old number.  Missing direct pairs are derived by inversion or
triangulation through a pivot currency (USD by default); a derived rate is only as fresh as its
oldest leg.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Protocol

from bot.core.clock import Clock, SystemClock
from bot.core.decimals import to_decimal
from bot.core.money import Money

__all__ = [
    "FXError",
    "FXRate",
    "FXRateSource",
    "FXService",
    "MissingFXRateError",
    "StaleFXRateError",
]


class FXError(LookupError):
    pass


class MissingFXRateError(FXError):
    pass


class StaleFXRateError(FXError):
    pass


@dataclass(frozen=True)
class FXRate:
    """``1 base = rate quote``  (for example base=EUR, quote=USD, rate=1.08)."""

    base: str
    quote: str
    rate: Decimal
    as_of: datetime
    source: str

    def __post_init__(self) -> None:
        if self.as_of.tzinfo is None:
            raise ValueError("FXRate.as_of must be timezone-aware")
        if to_decimal(self.rate) <= 0:
            raise ValueError("FX rate must be positive")


class FXRateSource(Protocol):
    name: str

    async def fetch(self, pairs: Sequence[tuple[str, str]]) -> list[FXRate]: ...


class FXService:
    def __init__(
        self,
        base_currency: str,
        *,
        max_age: timedelta = timedelta(seconds=60),
        clock: Clock | None = None,
        pivot: str = "USD",
    ) -> None:
        self.base_currency = base_currency
        self._max_age = max_age
        self._clock: Clock = clock or SystemClock()
        self._pivot = pivot
        self._rates: dict[tuple[str, str], FXRate] = {}

    # ------------------------------------------------------------------ rates in
    def set_rate(self, rate: FXRate) -> None:
        self._rates[(rate.base, rate.quote)] = rate

    async def refresh(self, source: FXRateSource, pairs: Sequence[tuple[str, str]]) -> int:
        """Pull fresh rates from ``source``; returns how many were stored."""
        fetched = await source.fetch(pairs)
        for rate in fetched:
            self.set_rate(rate)
        return len(fetched)

    # ------------------------------------------------------------------ lookups
    def rate_info(self, from_ccy: str, to_ccy: str) -> tuple[Decimal, datetime]:
        """Rate and the timestamp of its oldest input.  Raises if missing or stale."""
        if from_ccy == to_ccy:
            return Decimal(1), self._clock.now()
        rate, as_of = self._lookup(from_ccy, to_ccy)
        age = self._clock.now() - as_of
        if age > self._max_age:
            raise StaleFXRateError(
                f"{from_ccy}/{to_ccy} rate is {age} old (limit {self._max_age}); refresh FX rates"
            )
        return rate, as_of

    def rate(self, from_ccy: str, to_ccy: str) -> Decimal:
        return self.rate_info(from_ccy, to_ccy)[0]

    def _direct(self, a: str, b: str) -> tuple[Decimal, datetime] | None:
        found = self._rates.get((a, b))
        if found is not None:
            return found.rate, found.as_of
        inverse = self._rates.get((b, a))
        if inverse is not None:
            return Decimal(1) / inverse.rate, inverse.as_of
        return None

    def _lookup(self, from_ccy: str, to_ccy: str) -> tuple[Decimal, datetime]:
        direct = self._direct(from_ccy, to_ccy)
        if direct is not None:
            return direct
        first = self._direct(from_ccy, self._pivot)
        second = self._direct(self._pivot, to_ccy)
        if first is not None and second is not None:
            return first[0] * second[0], min(first[1], second[1])
        raise MissingFXRateError(f"no FX rate available for {from_ccy}/{to_ccy}")

    # ------------------------------------------------------------------ conversion
    def convert(self, money: Money, to_ccy: str) -> Money:
        """Convert at full precision (round for display with ``Money.rounded``)."""
        if money.currency == to_ccy:
            return money
        return Money(amount=money.amount * self.rate(money.currency, to_ccy), currency=to_ccy)

    def to_base(self, money: Money) -> Money:
        return self.convert(money, self.base_currency)
