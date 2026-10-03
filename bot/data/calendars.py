"""Exchange calendars: ``exchange_calendars`` as a baseline, overridden by rule-pack data.

The rule pack is authoritative (bug class #22).  ``exchange_calendars`` only fills in where a pack
has no holiday data for a year - and it has no NSE or MCX calendar at all (BSE's is used as an
approximation and reported as such).  ``CalendarService.check_session`` is what the Live Preflight
uses to verify *today's* session and to warn when an answer is only approximate.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from functools import lru_cache

import exchange_calendars as xcals
import pandas as pd

from bot.core.enums import AssetClass
from bot.markets.pack import DataDrivenRulePack
from bot.markets.registry import RulePackRegistry
from bot.markets.schedule import BaselineCalendar, Coverage
from bot.markets.types import SessionState

__all__ = [
    "CalendarService",
    "ExchangeCalendarsBaseline",
    "SessionCheck",
    "exchange_calendars_factory",
]


class ExchangeCalendarsBaseline:
    """Adapts an ``exchange_calendars`` calendar to the ``BaselineCalendar`` protocol."""

    def __init__(self, code: str) -> None:
        self._cal = xcals.get_calendar(code)
        self.code = code

    def is_session(self, day: date) -> bool | None:
        stamp = pd.Timestamp(day)
        if stamp < self._cal.first_session or stamp > self._cal.last_session:
            return None  # outside the library's range: unknown, not "closed"
        return bool(self._cal.is_session(stamp))

    def early_close(self, day: date) -> time | None:
        stamp = pd.Timestamp(day)
        if self.is_session(day) is not True or stamp not in self._cal.early_closes:
            return None
        close = self._cal.session_close(stamp).tz_convert(self._cal.tz)
        return time(close.hour, close.minute)


@lru_cache(maxsize=64)
def _build_baseline(code: str) -> BaselineCalendar | None:
    try:
        return ExchangeCalendarsBaseline(code)
    except Exception:  # unknown calendar code: no baseline, pack data must cover the date
        return None


def exchange_calendars_factory(code: str) -> BaselineCalendar | None:
    """``BaselineFactory`` for ``build_registry``: returns ``None`` for unknown codes."""
    return _build_baseline(code)


@dataclass(frozen=True)
class SessionCheck:
    ok: bool
    state: SessionState
    coverage: Coverage
    approximate: bool  # answered only by the baseline calendar: verify manually
    detail: str


class CalendarService:
    def __init__(self, registry: RulePackRegistry) -> None:
        self._registry = registry

    def check_session(self, exchange: str, asset_class: AssetClass, at: datetime) -> SessionCheck:
        """Is the calendar known for ``at``'s date, and what is the session state?"""
        pack = self._registry.pack_for_exchange(exchange)
        if not isinstance(pack, DataDrivenRulePack):
            return SessionCheck(
                False, SessionState.UNKNOWN, Coverage.NONE, False, f"no rule pack for {exchange}"
            )
        state, _ = pack.session_state(exchange, asset_class, at)
        local_day = pack.local_date(exchange, at)
        coverage = pack.calendar_coverage(exchange, asset_class, local_day)
        if state is SessionState.UNKNOWN or coverage is Coverage.NONE:
            return SessionCheck(
                False,
                SessionState.UNKNOWN,
                Coverage.NONE,
                False,
                f"{exchange}: trading calendar unknown for {local_day}; update the rule data",
            )
        approximate = coverage is Coverage.BASELINE
        detail = f"{exchange}: {state.value} ({coverage.value} calendar)"
        if approximate:
            detail += " - approximate, verify against the exchange's official holiday list"
        return SessionCheck(True, state, coverage, approximate, detail)

    def is_trading_day(self, exchange: str, asset_class: AssetClass, day: date) -> bool | None:
        pack = self._registry.pack_for_exchange(exchange)
        return None if pack is None else pack.is_trading_day(exchange, asset_class, day)
