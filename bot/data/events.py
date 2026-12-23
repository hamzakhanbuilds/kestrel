"""Economic/event calendar used by the Risk Engine's event blackout (SPEC §5, §8.3).

Central-bank decisions, CPI releases, India's Union Budget day, earnings.  The interface is small
so any provider (a file the seller maintains, a paid feed) can back it.

The running bot reads a bundled calendar (``bot/data/event_calendar.yaml``, compiled from the
central banks' and statistics offices' published schedules and shipped with every release) plus
the customer's own ``<data_dir>/events.yaml`` (earnings, local events), which is re-read when it
changes.  A calendar declares ``valid_until``: after that date it is out of date, and the Risk
Engine refuses new entries rather than trade without a blackout (fail closed; DECISIONS 94).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta
from enum import IntEnum, StrEnum
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from bot.core.dataio import load_yaml
from bot.core.types import UtcDatetime

__all__ = [
    "BUNDLED_CALENDAR",
    "EventCalendar",
    "EventCategory",
    "EventImpact",
    "LayeredEventCalendar",
    "MarketEvent",
    "StaticEventCalendar",
    "active_blackout",
]

BUNDLED_CALENDAR = Path(__file__).with_name("event_calendar.yaml")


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
    # the event occupies [ts, ts + duration]: an unfixed release minute, or a stretch of unknown dates
    duration_minutes: int = Field(default=0, ge=0, le=366 * 24 * 60)
    source: str | None = None


class EventCalendar(Protocol):
    @property
    def valid_until(self) -> date | None:
        """Last day the calendar is known to be complete (``None``: no declared end)."""
        ...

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

    def __init__(
        self, events: Sequence[MarketEvent] = (), *, valid_until: date | None = None
    ) -> None:
        self._events = sorted(events, key=lambda e: e.ts)
        self._valid_until = valid_until

    @property
    def valid_until(self) -> date | None:
        return self._valid_until

    @classmethod
    def from_yaml(cls, path: Path | str) -> StaticEventCalendar:
        raw = load_yaml(path) or {}
        until = raw.get("valid_until")
        return cls(
            [MarketEvent.model_validate(item) for item in raw.get("events", [])],
            valid_until=date.fromisoformat(str(until)) if until is not None else None,
        )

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
            event_end = event.ts + timedelta(minutes=event.duration_minutes)
            if event_end < start or event.ts > end or event.impact < min_impact:
                continue
            market_ok = not event.markets or exchange is None or exchange in event.markets
            instrument_ok = not event.instrument_keys or instrument_key in event.instrument_keys
            if market_ok and instrument_ok:
                out.append(event)
        return out


class LayeredEventCalendar:
    """The bundled calendar plus the customer's file, re-read whenever that file changes.

    ``valid_until`` is the later of the two declared ends (a customer who maintains a newer full
    calendar can extend it).  A customer file that cannot be read is ignored with an alert from
    the caller (``problem``); the bundled calendar still applies.
    """

    def __init__(self, bundled: Path | str = BUNDLED_CALENDAR, local: Path | None = None) -> None:
        self._bundled = StaticEventCalendar.from_yaml(bundled)
        self._local_path = local
        self._local: StaticEventCalendar | None = None
        self._stamp: tuple[int, int] | None = None
        self.problem: str | None = None

    def _current_local(self) -> StaticEventCalendar | None:
        path = self._local_path
        if path is None or not path.exists():
            self._local, self._stamp, self.problem = None, None, None
            return None
        st = path.stat()
        stamp = (st.st_mtime_ns, st.st_size)
        if stamp != self._stamp:
            self._stamp = stamp
            try:
                self._local, self.problem = StaticEventCalendar.from_yaml(path), None
            except Exception as exc:  # a broken customer file: keep the bundled calendar only
                self._local, self.problem = None, f"{path}: {type(exc).__name__}: {exc}"
        return self._local

    @property
    def valid_until(self) -> date | None:
        ends = [c.valid_until for c in (self._bundled, self._current_local()) if c is not None]
        known = [d for d in ends if d is not None]
        return max(known) if known else None

    def events_between(
        self,
        start: datetime,
        end: datetime,
        *,
        exchange: str | None = None,
        instrument_key: str | None = None,
        min_impact: EventImpact = EventImpact.HIGH,
    ) -> list[MarketEvent]:
        out = self._bundled.events_between(
            start, end, exchange=exchange, instrument_key=instrument_key, min_impact=min_impact
        )
        local = self._current_local()
        if local is not None:
            out += local.events_between(
                start, end, exchange=exchange, instrument_key=instrument_key, min_impact=min_impact
            )
        return sorted(out, key=lambda e: e.ts)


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
    """The event whose blackout window (``ts - before`` .. ``ts + duration + after``) contains
    ``now``."""
    candidates = calendar.events_between(
        now - after,
        now + before,
        exchange=exchange,
        instrument_key=instrument_key,
        min_impact=min_impact,
    )
    return candidates[0] if candidates else None
