"""Economic/event calendar used by the Risk Engine's event blackout (SPEC §5, §8.3).

Central-bank decisions, CPI releases, India's Union Budget day, earnings.  The interface is small
so any provider (a file the seller maintains, a paid feed) can back it.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from enum import IntEnum, StrEnum
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from bot.core.dataio import load_yaml
from bot.core.types import UtcDatetime

__all__ = [
    "EventCalendar",
    "EventCategory",
    "EventImpact",
    "MarketEvent",
    "StaticEventCalendar",
    "active_blackout",
]


class EventImpact(IntEnum):
    LOW = 1
    MEDIUM = 2
    HIGH = 3


class EventCategory(StrEnum):
    CENTRAL_BANK = "central_bank"
    INFLATION = "inflation"
    EMPLOYMENT = "employment"
    BUDGET = "budget"
    EARNINGS = "earnings"
    OTHER = "other"


class MarketEvent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    category: EventCategory = EventCategory.OTHER
    ts: UtcDatetime
    impact: EventImpact = EventImpact.HIGH
    markets: frozenset[str] = Field(default_factory=frozenset)  # exchange codes; empty = global
    instrument_keys: frozenset[str] = Field(default_factory=frozenset)  # e.g. earnings


class EventCalendar(Protocol):
    def events_between(
        self,
        start: datetime,
        end: datetime,
        *,
        exchange: str | None = None,
        instrument_key: str | None = None,
        min_impact: EventImpact = EventImpact.HIGH,
    ) -> list[MarketEvent]: ...


class StaticEventCalendar:
    """In-memory calendar, loadable from a YAML file the seller maintains."""

    def __init__(self, events: Sequence[MarketEvent] = ()) -> None:
        self._events = sorted(events, key=lambda e: e.ts)

    @classmethod
    def from_yaml(cls, path: Path | str) -> StaticEventCalendar:
        raw = load_yaml(path) or {}
        return cls([MarketEvent.model_validate(item) for item in raw.get("events", [])])

    def events_between(
        self,
        start: datetime,
        end: datetime,
        *,
        exchange: str | None = None,
        instrument_key: str | None = None,
        min_impact: EventImpact = EventImpact.HIGH,
    ) -> list[MarketEvent]:
        out: list[MarketEvent] = []
        for event in self._events:
            if not start <= event.ts <= end or event.impact < min_impact:
                continue
            market_ok = not event.markets or exchange is None or exchange in event.markets
            instrument_ok = not event.instrument_keys or instrument_key in event.instrument_keys
            if market_ok and instrument_ok:
                out.append(event)
        return out


def active_blackout(
    calendar: EventCalendar,
    now: datetime,
    *,
    before: timedelta,
    after: timedelta,
    exchange: str | None = None,
    instrument_key: str | None = None,
    min_impact: EventImpact = EventImpact.HIGH,
) -> MarketEvent | None:
    """The event whose blackout window (``ts - before`` .. ``ts + after``) contains ``now``."""
    candidates = calendar.events_between(
        now - after,
        now + before,
        exchange=exchange,
        instrument_key=instrument_key,
        min_impact=min_impact,
    )
    return candidates[0] if candidates else None
