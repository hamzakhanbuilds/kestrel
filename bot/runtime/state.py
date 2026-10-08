"""Small in-memory state the runtime keeps between ticks: recent bars, account snapshots and the last clock check."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from bot.core.clock import ClockCheck
from bot.core.market import Bar, Quote
from bot.core.money import Money
from bot.core.options import OptionChain
from bot.core.orders import AccountSummary
from bot.data.corporate_actions import CorporateAction, adjust_bars
from bot.risk.context import AccountSnapshot

__all__ = ["AccountBook", "BarStore", "ClockState", "QuoteBook"]


class BarStore:
    """Completed bars per instrument (oldest first), de-duplicated and capped."""

    def __init__(self, capacity: int = 800) -> None:
        self._bars: dict[str, list[Bar]] = {}
        self._capacity = capacity

    def add(self, bar: Bar) -> bool:
        """Store ``bar``; ``False`` if it is not newer than what is held (a replay or an out-of-order bar)."""
        held = self._bars.setdefault(bar.instrument_key, [])
        if held and bar.exchange_ts <= held[-1].exchange_ts:
            return False
        held.append(bar)
        del held[: -self._capacity]
        return True

    def adjust(self, key: str, actions: Sequence[CorporateAction]) -> int:
        """Back-adjust the held history of ``key`` for splits/bonuses; returns the bars changed."""
        held = self._bars.get(key)
        if not held:
            return 0
        adjusted = adjust_bars(held, actions)
        changed = sum(1 for a, b in zip(held, adjusted, strict=True) if a != b)
        self._bars[key] = adjusted
        return changed

    def get(self, key: str, n: int | None = None) -> Sequence[Bar]:
        held = self._bars.get(key, [])
        return held if n is None else held[-n:]

    def last(self, key: str) -> Bar | None:
        held = self._bars.get(key)
        return held[-1] if held else None

    def seed(self, key: str, bars: Sequence[Bar]) -> int:
        return sum(1 for bar in sorted(bars, key=lambda b: b.exchange_ts) if self.add(bar))


class QuoteBook:
    def __init__(self) -> None:
        self._quotes: dict[str, Quote] = {}

    def update(self, quote: Quote) -> None:
        held = self._quotes.get(quote.instrument_key)
        if held is None or quote.exchange_ts >= held.exchange_ts:
            self._quotes[quote.instrument_key] = quote

    def get(self, key: str) -> Quote | None:
        return self._quotes.get(key)


class ChainBook:
    """The latest option chain per underlying symbol, with the time it was fetched (G-03).  A chain older than
    ``max_age`` is not served: stale prices must look absent, not current."""

    def __init__(self, max_age: timedelta = timedelta(minutes=15)) -> None:
        self.max_age = max_age
        self._chains: dict[str, tuple[OptionChain, datetime]] = {}

    def put(self, chain: OptionChain, fetched_at: datetime) -> None:
        self._chains[chain.underlying] = (chain, fetched_at)

    def fetched_at(self, underlying: str) -> datetime | None:
        held = self._chains.get(underlying)
        return held[1] if held else None

    def get(self, underlying: str, now: datetime) -> OptionChain | None:
        held = self._chains.get(underlying)
        if held is None or now - held[1] > self.max_age:
            return None
        return held[0]


@dataclass
class AccountBook:
    """The latest reconciled snapshot per adapter (the Risk Engine refuses snapshots older than 120 s)."""

    _summaries: dict[str, tuple[AccountSummary, datetime]] = field(default_factory=dict)

    def update(self, adapter: str, summary: AccountSummary, at: datetime) -> None:
        self._summaries[adapter] = (summary, at)

    def snapshots(self, reconciled: dict[str, bool]) -> tuple[AccountSnapshot, ...]:
        return tuple(
            AccountSnapshot(adapter, summary, reconciled.get(adapter, False), at)
            for adapter, (summary, at) in sorted(self._summaries.items())
        )

    def adapters(self) -> list[str]:
        return sorted(self._summaries)

    def equity(self, adapter: str) -> Money | None:
        found = self._summaries.get(adapter)
        return found[0].equity if found else None


@dataclass
class ClockState:
    """The last NTP check (hourly).  ``None`` means it has never run: the Risk Engine then refuses to trade."""

    check: ClockCheck | None = None
    checked_at: datetime | None = None
