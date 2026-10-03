"""Trading sessions, holidays and half-days.  This is the only place local time is handled.

Everything outside ``bot.markets`` works in UTC (bug class #5).  A schedule is defined in the
exchange's local wall-clock time and converted with ``zoneinfo`` (so DST transitions are right
by construction).  Holiday knowledge comes from, in order of precedence:

1. the rule pack's own data (special sessions, holidays, early closes) - authoritative;
2. an optional *baseline* calendar (``exchange_calendars``, wired in by ``bot.data``);
3. the plain weekday pattern - but only if the pack declares its holiday data complete for
   that year.  Otherwise the answer is UNKNOWN and the order is rejected (fail closed).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from typing import Protocol
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator

from bot.core.enums import AssetClass, OrderType
from bot.markets.types import SessionKind, SessionState

__all__ = [
    "BaselineCalendar",
    "BaselineFactory",
    "Coverage",
    "EarlyClose",
    "Holiday",
    "ScheduleDef",
    "SessionDef",
    "SessionSchedule",
    "SessionWindow",
    "SpecialSession",
    "Weekday",
]


class Weekday(StrEnum):
    MON = "MON"
    TUE = "TUE"
    WED = "WED"
    THU = "THU"
    FRI = "FRI"
    SAT = "SAT"
    SUN = "SUN"

    @property
    def day_index(self) -> int:
        return list(Weekday).index(self)  # Monday = 0 (matches date.weekday())


class Coverage(StrEnum):
    PACK = "pack"  # the pack's own holiday data covers this date
    BASELINE = "baseline"  # answered by the baseline calendar (approximation, flag in preflight)
    PATTERN = "pattern"  # 24/7 or 24/5 markets: no holiday data needed
    NONE = "none"  # unknown -> fail closed


class BaselineCalendar(Protocol):
    def is_session(self, day: date) -> bool | None:
        """True/False if known, ``None`` if the baseline does not cover ``day``."""
        ...

    def early_close(self, day: date) -> time | None:
        """Local early-close time for ``day`` if it is a half day, else ``None``."""
        ...


BaselineFactory = Callable[[str], BaselineCalendar | None]


class SessionDef(BaseModel):
    """One trading session in exchange-local time.

    ``start_day_offset``/``end_day_offset`` shift the calendar day relative to the *trade date*
    (CME's session for trade date Monday starts Sunday 17:00, offset -1).  ``end_dst`` lets a
    session end at a different time while ``dst_zone`` is on daylight time (MCX follows US DST).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    kind: SessionKind
    start: time
    end: time
    start_day_offset: int = 0
    end_day_offset: int = 0
    end_dst: time | None = None
    dst_zone: str | None = None
    order_types: frozenset[OrderType] | None = None  # None: every type the exchange supports

    @model_validator(mode="after")
    def _checks(self) -> SessionDef:
        if (self.end_dst is None) != (self.dst_zone is None):
            raise ValueError("end_dst and dst_zone must be given together")
        if self.start_day_offset == self.end_day_offset and self.end <= self.start:
            raise ValueError(f"session {self.name}: end must be after start")
        return self


class Holiday(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    date: date
    name: str
    closed_sessions: frozenset[str] | None = None  # None: the whole day is closed


class EarlyClose(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    date: date
    name: str
    close: time


class SpecialSession(BaseModel):
    """A one-off session on a date that would otherwise be closed/different (e.g. Muhurat)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    date: date
    name: str
    sessions: tuple[SessionDef, ...]


class WeeklyPoint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    day: Weekday
    time: time


class ScheduleDef(BaseModel):
    """Trading calendar for a group of asset classes on one exchange."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    applies_to: frozenset[AssetClass] | None = None  # None: all asset classes
    kind: str = "daily"  # daily | weekly | always
    weekdays: frozenset[Weekday] = frozenset(
        {Weekday.MON, Weekday.TUE, Weekday.WED, Weekday.THU, Weekday.FRI}
    )
    sessions: tuple[SessionDef, ...] = ()
    weekly_open: WeeklyPoint | None = None
    weekly_close: WeeklyPoint | None = None
    holidays: tuple[Holiday, ...] = ()
    early_closes: tuple[EarlyClose, ...] = ()
    special_sessions: tuple[SpecialSession, ...] = ()
    baseline_calendar: str | None = None  # exchange_calendars code used as a fallback
    holiday_coverage_years: frozenset[int] = Field(default_factory=frozenset)

    @model_validator(mode="after")
    def _checks(self) -> ScheduleDef:
        if self.kind not in ("daily", "weekly", "always"):
            raise ValueError("schedule kind must be daily, weekly or always")
        if self.kind == "daily" and not self.sessions:
            raise ValueError(f"schedule {self.id}: daily schedules need sessions")
        if self.kind == "weekly" and not (self.weekly_open and self.weekly_close):
            raise ValueError(f"schedule {self.id}: weekly schedules need weekly_open/close")
        return self


@dataclass(frozen=True)
class _DayRules:
    is_open: bool | None  # None: calendar unknown
    closed_sessions: frozenset[str] = frozenset()
    early_close: time | None = None


@dataclass(frozen=True)
class SessionWindow:
    name: str
    kind: SessionKind
    start: datetime  # UTC
    end: datetime  # UTC
    order_types: frozenset[OrderType] | None

    def contains(self, at: datetime) -> bool:
        return self.start <= at < self.end


_KIND_TO_STATE = {
    SessionKind.PRE_OPEN: SessionState.PRE_OPEN,
    SessionKind.OPENING_AUCTION: SessionState.OPENING_AUCTION,
    SessionKind.CONTINUOUS: SessionState.CONTINUOUS,
    SessionKind.CLOSING_AUCTION: SessionState.CLOSING_AUCTION,
    SessionKind.EXTENDED: SessionState.EXTENDED,
    SessionKind.POST_CLOSE: SessionState.POST_CLOSE,
}


class SessionSchedule:
    """Answers "is this exchange open at time T?" for one schedule definition."""

    def __init__(
        self,
        definition: ScheduleDef,
        timezone: str,
        baseline: BaselineCalendar | None = None,
    ) -> None:
        self.definition = definition
        self.tz = ZoneInfo(timezone)
        self._baseline = baseline
        self._holidays = {h.date: h for h in definition.holidays}
        self._early = {e.date: e for e in definition.early_closes}
        self._special = {s.date: s for s in definition.special_sessions}

    # ------------------------------------------------------------------ coverage
    def coverage(self, day: date) -> Coverage:
        d = self.definition
        if d.kind in ("weekly", "always"):
            return Coverage.PATTERN
        if day in self._special or day in self._holidays or day in self._early:
            return Coverage.PACK
        if day.year in d.holiday_coverage_years:
            return Coverage.PACK
        if self._baseline is not None and self._baseline.is_session(day) is not None:
            return Coverage.BASELINE
        return Coverage.NONE

    # ------------------------------------------------------------------ trade-date windows
    def windows_for_date(self, day: date) -> list[SessionWindow] | None:
        """Session windows (UTC) for *trade date* ``day``; ``[]`` if closed; ``None`` if unknown."""
        kind = self.definition.kind
        if kind == "weekly":
            return None  # weekly markets are queried with state_at(); trade dates are not used
        if kind == "always":
            start = datetime.combine(day, time(0), tzinfo=self.tz).astimezone(UTC)
            end = start + timedelta(days=1)
            return [SessionWindow("always", SessionKind.CONTINUOUS, start, end, None)]
        special = self._special.get(day)
        if special is not None:
            return [self._window(s, day) for s in special.sessions]
        rules = self._day_rules(day)
        if rules.is_open is None:
            return None
        if not rules.is_open:
            return []
        windows: list[SessionWindow] = []
        for session in self.definition.sessions:
            if session.name in rules.closed_sessions:
                continue
            window = self._window(session, day)
            if rules.early_close is not None:
                clipped = self._clip(window, day, rules.early_close)
                if clipped is None:
                    continue
                window = clipped
            windows.append(window)
        return windows

    def _day_rules(self, day: date) -> _DayRules:  # noqa: PLR0911 - flat decision table
        """Open/closed/unknown for a regular (non-special) trade date, plus partial closures."""
        if list(Weekday)[day.weekday()] not in self.definition.weekdays:
            return _DayRules(is_open=False)  # weekend: closed regardless of holiday coverage
        closed_sessions: frozenset[str] = frozenset()
        holiday = self._holidays.get(day)
        if holiday is not None:
            if holiday.closed_sessions is None:
                return _DayRules(is_open=False)
            closed_sessions = holiday.closed_sessions
        if day in self._early:
            return _DayRules(True, closed_sessions, self._early[day].close)
        if holiday is not None:
            return _DayRules(True, closed_sessions)
        coverage = self.coverage(day)
        if coverage is Coverage.NONE:
            return _DayRules(is_open=None)
        if coverage is Coverage.BASELINE:
            assert self._baseline is not None
            if self._baseline.is_session(day) is False:
                return _DayRules(is_open=False)
            return _DayRules(True, closed_sessions, self._baseline.early_close(day))
        return _DayRules(True, closed_sessions)

    def _clip(self, window: SessionWindow, day: date, early: time) -> SessionWindow | None:
        """Apply an early close: drop sessions that start after it, truncate ones that span it."""
        cutoff = datetime.combine(day, early, tzinfo=self.tz).astimezone(UTC)
        if window.start >= cutoff:
            return None  # conservative: drop sessions that would start after the early close
        if window.end > cutoff:
            return SessionWindow(window.name, window.kind, window.start, cutoff, window.order_types)
        return window

    def _window(self, session: SessionDef, day: date) -> SessionWindow:
        start_day = day + timedelta(days=session.start_day_offset)
        end_day = day + timedelta(days=session.end_day_offset)
        end_time = session.end
        if session.dst_zone is not None and session.end_dst is not None:
            probe = datetime.combine(end_day, time(12), tzinfo=ZoneInfo(session.dst_zone))
            if probe.dst():
                end_time = session.end_dst
        start = datetime.combine(start_day, session.start, tzinfo=self.tz).astimezone(UTC)
        end = datetime.combine(end_day, end_time, tzinfo=self.tz).astimezone(UTC)
        return SessionWindow(session.name, session.kind, start, end, session.order_types)

    # ------------------------------------------------------------------ point-in-time queries
    def state_at(self, at: datetime) -> tuple[SessionState, SessionWindow | None]:
        """Session state at UTC instant ``at`` (plus the window, when inside one)."""
        if at.tzinfo is None:
            raise ValueError("state_at requires an aware datetime")
        at = at.astimezone(UTC)
        d = self.definition
        if d.kind == "always":
            return SessionState.CONTINUOUS, None
        if d.kind == "weekly":
            return (SessionState.CONTINUOUS if self._weekly_open(at) else SessionState.CLOSED), None
        local_day = at.astimezone(self.tz).date()
        unknown = False
        # A trade date can own windows on the previous/next calendar day (CME, MCX late night).
        for offset in (-1, 0, 1):
            trade_day = local_day + timedelta(days=offset)
            windows = self.windows_for_date(trade_day)
            if windows is None:
                if offset == 0:
                    unknown = True
                continue
            for window in windows:
                if window.contains(at):
                    return _KIND_TO_STATE[window.kind], window
        return (SessionState.UNKNOWN if unknown else SessionState.CLOSED), None

    def is_trading_day(self, day: date) -> bool | None:
        windows = self.windows_for_date(day)
        return None if windows is None else bool(windows)

    def next_open(self, at: datetime, *, horizon_days: int = 14) -> datetime | None:
        """Start of the next session window after ``at`` (UTC), or ``None`` if unknown."""
        at = at.astimezone(UTC)
        if self.definition.kind == "always":
            return at
        if self.definition.kind == "weekly":
            probe = at
            for _ in range(horizon_days * 24 * 4):
                if self._weekly_open(probe):
                    return probe
                probe += timedelta(minutes=15)
            return None
        local_day = at.astimezone(self.tz).date()
        for offset in range(-1, horizon_days):
            windows = self.windows_for_date(local_day + timedelta(days=offset))
            if not windows:
                continue
            for window in windows:
                if window.start > at:
                    return window.start
        return None

    def _weekly_open(self, at: datetime) -> bool:
        d = self.definition
        assert d.weekly_open is not None and d.weekly_close is not None
        local = at.astimezone(self.tz)

        def minute_of_week(day: Weekday, clock: time) -> int:  # week runs Sunday..Saturday
            return ((day.day_index + 1) % 7) * 1440 + clock.hour * 60 + clock.minute

        now = ((local.weekday() + 1) % 7) * 1440 + local.hour * 60 + local.minute
        opening = minute_of_week(d.weekly_open.day, d.weekly_open.time)
        closing = minute_of_week(d.weekly_close.day, d.weekly_close.time)
        return opening <= now < closing
