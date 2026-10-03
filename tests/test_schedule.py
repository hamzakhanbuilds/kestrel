"""Sessions, holidays, half-days and DST (bug classes #5 and #22)."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

import pytest

from bot.core.enums import AssetClass, OrderType
from bot.markets import RulePackRegistry, SessionState
from bot.markets.pack import DataDrivenRulePack
from bot.markets.schedule import (
    Coverage,
    EarlyClose,
    Holiday,
    ScheduleDef,
    SessionDef,
    SessionSchedule,
    SpecialSession,
)
from bot.markets.types import SessionKind

EQ = AssetClass.EQUITY


def utc(y: int, mo: int, d: int, h: int, mi: int = 0) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=UTC)


def state(
    registry: RulePackRegistry, exchange: str, at: datetime, ac: AssetClass = EQ
) -> SessionState:
    pack = registry.pack_for_exchange(exchange)
    assert isinstance(pack, DataDrivenRulePack)
    return pack.session_state(exchange, ac, at)[0]


class TestUSDaylightSaving:
    """US clocks go forward Sun 2026-03-08 and back Sun 2026-11-01."""

    def test_open_moves_one_hour_in_utc_across_the_spring_transition(
        self, registry: RulePackRegistry
    ) -> None:
        # Fri 6 Mar (EST, UTC-5): 09:30 ET = 14:30Z.   Mon 9 Mar (EDT, UTC-4): 09:30 ET = 13:30Z.
        assert state(registry, "XNYS", utc(2026, 3, 6, 14, 29)) is SessionState.EXTENDED
        assert state(registry, "XNYS", utc(2026, 3, 6, 14, 30)) is SessionState.CONTINUOUS
        assert state(registry, "XNYS", utc(2026, 3, 9, 13, 29)) is SessionState.EXTENDED
        assert state(registry, "XNYS", utc(2026, 3, 9, 13, 30)) is SessionState.CONTINUOUS
        assert (
            state(registry, "XNYS", utc(2026, 3, 9, 19, 59)) is SessionState.CONTINUOUS
        )  # 15:59 EDT
        assert state(registry, "XNYS", utc(2026, 3, 9, 20, 0)) is SessionState.EXTENDED  # 16:00 EDT

    def test_autumn_transition(self, registry: RulePackRegistry) -> None:
        # Fri 30 Oct (EDT): open 13:30Z.  Mon 2 Nov (EST): open 14:30Z.
        assert state(registry, "XNYS", utc(2026, 10, 30, 13, 30)) is SessionState.CONTINUOUS
        assert state(registry, "XNYS", utc(2026, 11, 2, 13, 30)) is SessionState.EXTENDED
        assert state(registry, "XNYS", utc(2026, 11, 2, 14, 30)) is SessionState.CONTINUOUS

    def test_us_and_eu_shift_on_different_dates(self, registry: RulePackRegistry) -> None:
        # Between 8 and 29 March the US is on summer time but Europe is not: Xetra's open (09:00 CET
        # = 08:00Z) and NYSE's (13:30Z) are 5h30 apart instead of the usual 6h30.
        assert state(registry, "XETR", utc(2026, 3, 16, 8, 0)) is SessionState.CONTINUOUS
        assert state(registry, "XETR", utc(2026, 3, 16, 7, 59)) is SessionState.OPENING_AUCTION
        assert state(registry, "XNYS", utc(2026, 3, 16, 13, 30)) is SessionState.CONTINUOUS


class TestEuropeDaylightSaving:
    def test_xetra_open_shifts_at_the_last_sunday_of_march(
        self, registry: RulePackRegistry
    ) -> None:
        # Fri 27 Mar (CET, UTC+1): 09:00 = 08:00Z.   Mon 30 Mar (CEST, UTC+2): 09:00 = 07:00Z.
        assert state(registry, "XETR", utc(2026, 3, 27, 8, 0)) is SessionState.CONTINUOUS
        assert state(registry, "XETR", utc(2026, 3, 27, 7, 59)) is SessionState.OPENING_AUCTION
        assert state(registry, "XETR", utc(2026, 3, 30, 7, 0)) is SessionState.CONTINUOUS
        assert state(registry, "XETR", utc(2026, 3, 30, 6, 59)) is SessionState.OPENING_AUCTION

    def test_london_close_shifts(self, registry: RulePackRegistry) -> None:
        # LSE closes 16:30 local: Fri 27 Mar (GMT) = 16:30Z ; Mon 30 Mar (BST) = 15:30Z.
        assert state(registry, "XLON", utc(2026, 3, 27, 16, 29)) is SessionState.CONTINUOUS
        assert state(registry, "XLON", utc(2026, 3, 30, 15, 29)) is SessionState.CONTINUOUS
        assert state(registry, "XLON", utc(2026, 3, 30, 15, 30)) is SessionState.CLOSING_AUCTION


class TestAustraliaDaylightSaving:
    """Southern hemisphere: DST starts Sun 2026-10-04 (AEST UTC+10 -> AEDT UTC+11)."""

    def test_asx_open_shifts_the_opposite_way(self, registry: RulePackRegistry) -> None:
        # Fri 2 Oct 10:00 AEST = 00:00Z.  Mon 5 Oct 10:00 AEDT = 23:00Z on Sunday 4 Oct.
        assert state(registry, "XASX", utc(2026, 10, 2, 0, 0)) is SessionState.CONTINUOUS
        assert state(registry, "XASX", utc(2026, 10, 1, 23, 59)) is SessionState.PRE_OPEN
        assert state(registry, "XASX", utc(2026, 10, 4, 23, 0)) is SessionState.CONTINUOUS
        assert state(registry, "XASX", utc(2026, 10, 4, 22, 59)) is SessionState.PRE_OPEN


class TestIndia:
    """India has no DST; IST is a fixed UTC+05:30."""

    @pytest.mark.parametrize("month", [1, 7, 10])
    def test_ist_conversion_is_constant_through_the_year(
        self, registry: RulePackRegistry, month: int
    ) -> None:
        day = {1: 5, 7: 6, 10: 1}[month]  # a weekday that is not a holiday
        assert (
            state(registry, "XNSE", utc(2026, month, day, 3, 45)) is SessionState.CONTINUOUS
        )  # 09:15 IST
        assert state(registry, "XNSE", utc(2026, month, day, 3, 44)) is SessionState.PRE_OPEN
        assert (
            state(registry, "XNSE", utc(2026, month, day, 9, 59)) is SessionState.CONTINUOUS
        )  # 15:29 IST
        assert (
            state(registry, "XNSE", utc(2026, month, day, 10, 0)) is SessionState.CLOSED
        )  # 15:30 IST
        assert (
            state(registry, "XNSE", utc(2026, month, day, 3, 29)) is SessionState.CLOSED
        )  # 08:59 IST

    def test_preopen_only_accepts_limit_orders(self, registry: RulePackRegistry) -> None:
        pack = registry.pack_for_exchange("XNSE")
        assert isinstance(pack, DataDrivenRulePack)
        st_, window = pack.session_state("XNSE", EQ, utc(2026, 10, 1, 3, 35))
        assert st_ is SessionState.PRE_OPEN and window is not None
        assert window.order_types == frozenset({OrderType.LIMIT})

    def test_holiday_weekend_and_official_2026_list(self, registry: RulePackRegistry) -> None:
        assert (
            state(registry, "XNSE", utc(2026, 10, 2, 5, 0)) is SessionState.CLOSED
        )  # Gandhi Jayanti
        assert state(registry, "XNSE", utc(2026, 10, 3, 5, 0)) is SessionState.CLOSED  # Saturday
        assert (
            state(registry, "XNSE", utc(2026, 1, 26, 5, 0)) is SessionState.CLOSED
        )  # Republic Day
        assert (
            state(registry, "XNSE", utc(2026, 11, 10, 5, 0)) is SessionState.CLOSED
        )  # Diwali Balipratipada
        assert state(registry, "XBOM", utc(2026, 10, 20, 5, 0)) is SessionState.CLOSED  # Dussehra

    def test_pack_holidays_are_authoritative_over_the_baseline(
        self, registry: RulePackRegistry
    ) -> None:
        pack = registry.pack_for_exchange("XNSE")
        assert isinstance(pack, DataDrivenRulePack)
        assert pack.calendar_coverage("XNSE", EQ, date(2026, 10, 1)) is Coverage.PACK
        # Municipal Corporation Election day (15 Jan 2026) is an NSE-only holiday that the
        # baseline BSE calendar may not know about: the pack must win.
        assert pack.is_trading_day("XNSE", EQ, date(2026, 1, 15)) is False

    def test_year_without_pack_data_falls_back_to_baseline_then_unknown(
        self, registry: RulePackRegistry
    ) -> None:
        pack = registry.pack_for_exchange("XNSE")
        assert isinstance(pack, DataDrivenRulePack)
        # 2027: pack has no list yet, baseline (XBOM) ends 2026-12-31 -> unknown -> fail closed.
        assert pack.calendar_coverage("XNSE", EQ, date(2027, 3, 2)) is Coverage.NONE
        assert state(registry, "XNSE", utc(2027, 3, 2, 5, 0)) is SessionState.UNKNOWN
        assert pack.is_trading_day("XNSE", EQ, date(2027, 3, 2)) is None
        # weekends are known closed even with no calendar data
        assert state(registry, "XNSE", utc(2027, 3, 6, 5, 0)) is SessionState.CLOSED

    def test_mcx_evening_close_follows_us_daylight_saving(self, registry: RulePackRegistry) -> None:
        crude = AssetClass.FUTURE
        # New York is on DST until 1 Nov 2026: MCX trades until 23:55 IST (18:25Z).
        assert state(registry, "XMCX", utc(2026, 10, 28, 18, 24), crude) is SessionState.CONTINUOUS
        assert state(registry, "XMCX", utc(2026, 10, 28, 18, 26), crude) is SessionState.CLOSED
        # After 1 Nov it closes at 23:30 IST (18:00Z).
        assert state(registry, "XMCX", utc(2026, 11, 4, 17, 59), crude) is SessionState.CONTINUOUS
        assert state(registry, "XMCX", utc(2026, 11, 4, 18, 1), crude) is SessionState.CLOSED


class TestUSHolidaysHalfDaysAndFutures:
    def test_holidays(self, registry: RulePackRegistry) -> None:
        assert (
            state(registry, "XNYS", utc(2026, 11, 26, 16, 0)) is SessionState.CLOSED
        )  # Thanksgiving
        assert (
            state(registry, "XNYS", utc(2026, 7, 3, 16, 0)) is SessionState.CLOSED
        )  # July 4 observed
        assert state(registry, "XNYS", utc(2026, 12, 25, 16, 0)) is SessionState.CLOSED

    def test_half_day_after_thanksgiving(self, registry: RulePackRegistry) -> None:
        # Fri 27 Nov 2026 closes 13:00 ET = 18:00Z.
        assert state(registry, "XNYS", utc(2026, 11, 27, 17, 59)) is SessionState.CONTINUOUS
        assert state(registry, "XNYS", utc(2026, 11, 27, 18, 0)) is SessionState.CLOSED
        assert (
            state(registry, "XNYS", utc(2026, 11, 27, 19, 0)) is SessionState.CLOSED
        )  # no after-hours

    def test_cme_globex_spans_midnight_and_has_a_daily_break(
        self, registry: RulePackRegistry
    ) -> None:
        fut = AssetClass.FUTURE
        # CDT (UTC-5) on 4-5 Oct 2026.  Sunday 17:00 CT = 22:00Z opens the Monday trade date.
        assert state(registry, "XCME", utc(2026, 10, 4, 21, 59), fut) is SessionState.CLOSED
        assert state(registry, "XCME", utc(2026, 10, 4, 22, 1), fut) is SessionState.CONTINUOUS
        assert state(registry, "XCME", utc(2026, 10, 5, 12, 0), fut) is SessionState.CONTINUOUS
        assert (
            state(registry, "XCME", utc(2026, 10, 5, 20, 59), fut) is SessionState.CONTINUOUS
        )  # 15:59 CT
        assert (
            state(registry, "XCME", utc(2026, 10, 5, 21, 30), fut) is SessionState.CLOSED
        )  # break
        assert state(registry, "XCME", utc(2026, 10, 5, 22, 1), fut) is SessionState.CONTINUOUS
        # Friday close 16:00 CT = 21:00Z; Saturday closed.
        assert state(registry, "XCME", utc(2026, 10, 9, 21, 1), fut) is SessionState.CLOSED
        assert state(registry, "XCME", utc(2026, 10, 10, 12, 0), fut) is SessionState.CLOSED


class TestForexAndCrypto:
    def test_forex_week_opens_sunday_17_new_york_across_dst(
        self, registry: RulePackRegistry
    ) -> None:
        fx = AssetClass.FX
        # Sun 1 Mar (EST): open 22:00Z.   Sun 8 Mar (EDT, clocks just changed): open 21:00Z.
        assert state(registry, "FOREX", utc(2026, 3, 1, 21, 30), fx) is SessionState.CLOSED
        assert state(registry, "FOREX", utc(2026, 3, 1, 22, 1), fx) is SessionState.CONTINUOUS
        assert state(registry, "FOREX", utc(2026, 3, 8, 21, 30), fx) is SessionState.CONTINUOUS
        assert state(registry, "FOREX", utc(2026, 3, 8, 20, 30), fx) is SessionState.CLOSED
        # Friday 17:00 EDT = 21:00Z closes the week.
        assert state(registry, "FOREX", utc(2026, 10, 2, 20, 59), fx) is SessionState.CONTINUOUS
        assert state(registry, "FOREX", utc(2026, 10, 2, 21, 1), fx) is SessionState.CLOSED
        assert state(registry, "FOREX", utc(2026, 10, 3, 12, 0), fx) is SessionState.CLOSED

    def test_crypto_never_closes(self, registry: RulePackRegistry) -> None:
        for at in (utc(2026, 12, 25, 3), utc(2026, 10, 3, 12), utc(2026, 1, 1, 0)):
            assert state(registry, "CRYPTO", at, AssetClass.CRYPTO) is SessionState.CONTINUOUS


class TestScheduleEngineDirectly:
    SESSIONS = (
        SessionDef(name="main", kind=SessionKind.CONTINUOUS, start=time(9, 0), end=time(17, 0)),
    )

    class Baseline:
        """A fake baseline calendar that knows one closure and one half-day."""

        def is_session(self, day: date) -> bool | None:
            if day.year != 2026:
                return None
            return day != date(2026, 6, 10)

        def early_close(self, day: date) -> time | None:
            return time(12, 0) if day == date(2026, 6, 11) else None

    def schedule(self, **kw: object) -> SessionSchedule:
        definition = ScheduleDef(id="t", sessions=self.SESSIONS, **kw)  # type: ignore[arg-type]
        return SessionSchedule(
            definition, "Europe/London", self.Baseline() if kw.get("baseline_calendar") else None
        )

    def test_baseline_closure_and_early_close(self) -> None:
        sched = self.schedule(baseline_calendar="X")
        assert sched.windows_for_date(date(2026, 6, 10)) == []
        windows = sched.windows_for_date(date(2026, 6, 11))
        assert windows is not None and windows[0].end == utc(2026, 6, 11, 11, 0)  # 12:00 BST
        assert sched.coverage(date(2026, 6, 12)) is Coverage.BASELINE

    def test_unknown_year_fails_closed_but_weekends_are_closed(self) -> None:
        sched = self.schedule(baseline_calendar="X")
        assert sched.windows_for_date(date(2031, 6, 10)) is None
        assert sched.windows_for_date(date(2031, 6, 7)) == []  # Saturday
        assert sched.state_at(utc(2031, 6, 10, 10))[0] is SessionState.UNKNOWN

    def test_declared_coverage_allows_pattern_only(self) -> None:
        sched = self.schedule(holiday_coverage_years=frozenset({2031}))
        assert sched.windows_for_date(date(2031, 6, 10)) is not None
        assert sched.state_at(utc(2031, 6, 10, 10))[0] is SessionState.CONTINUOUS

    def test_pack_holiday_beats_baseline_and_partial_closure(self) -> None:
        sched = self.schedule(
            baseline_calendar="X",
            holidays=(Holiday(date=date(2026, 6, 9), name="local"),),
            early_closes=(
                EarlyClose(date=date(2026, 6, 12), name="pack half day", close=time(13, 0)),
            ),
        )
        assert sched.windows_for_date(date(2026, 6, 9)) == []
        half = sched.windows_for_date(date(2026, 6, 12))
        assert half is not None and half[0].end == utc(2026, 6, 12, 12, 0)

    def test_special_session_on_a_closed_day(self) -> None:
        sched = self.schedule(
            baseline_calendar="X",
            holidays=(Holiday(date=date(2026, 6, 13), name="Sat"),),
            special_sessions=(
                SpecialSession(
                    date=date(2026, 6, 13), name="special",
                    sessions=(SessionDef(name="s", kind=SessionKind.CONTINUOUS, start=time(18, 15), end=time(19, 15)),),
                ),
            ),
        )  # fmt: skip
        assert sched.state_at(utc(2026, 6, 13, 17, 30))[0] is SessionState.CONTINUOUS
        assert sched.state_at(utc(2026, 6, 13, 12, 0))[0] is SessionState.CLOSED

    def test_partial_holiday_closes_only_named_sessions(self) -> None:
        defn = ScheduleDef(
            id="two",
            holiday_coverage_years=frozenset({2026}),
            sessions=(
                SessionDef(name="morning", kind=SessionKind.CONTINUOUS, start=time(9), end=time(12)),
                SessionDef(name="evening", kind=SessionKind.CONTINUOUS, start=time(17), end=time(21)),
            ),
            holidays=(Holiday(date=date(2026, 6, 9), name="morning closed", closed_sessions=frozenset({"morning"})),),
        )  # fmt: skip
        sched = SessionSchedule(defn, "UTC")
        assert [w.name for w in sched.windows_for_date(date(2026, 6, 9)) or []] == ["evening"]

    def test_next_open_skips_weekend(self) -> None:
        sched = self.schedule(holiday_coverage_years=frozenset({2026}))
        friday_evening = utc(2026, 6, 12, 20, 0)
        assert sched.next_open(friday_evening) == utc(2026, 6, 15, 8, 0)  # Monday 09:00 BST

    def test_session_definitions_are_validated(self) -> None:
        with pytest.raises(ValueError):
            SessionDef(name="bad", kind=SessionKind.CONTINUOUS, start=time(10), end=time(9))
        with pytest.raises(ValueError):
            ScheduleDef(id="empty")
        with pytest.raises(ValueError):
            ScheduleDef(id="w", kind="weekly")

    def test_naive_datetime_rejected(self) -> None:
        sched = self.schedule(holiday_coverage_years=frozenset({2026}))
        with pytest.raises(ValueError):
            sched.state_at(datetime(2026, 6, 9, 10))  # noqa: DTZ001


class TestSettlement:
    def test_india_t_plus_1_skips_the_gandhi_jayanti_holiday(
        self, registry: RulePackRegistry
    ) -> None:
        pack = registry.pack_for_exchange("XNSE")
        assert isinstance(pack, DataDrivenRulePack)
        # Thu 1 Oct 2026 -> T+1 would be Fri 2 Oct (holiday) -> Mon 5 Oct.
        assert pack.settlement_date("XNSE", EQ, date(2026, 10, 1)) == date(2026, 10, 5)

    def test_us_t_plus_1_over_weekend_and_unknown_asset(self, registry: RulePackRegistry) -> None:
        pack = registry.pack_for_exchange("XNYS")
        assert isinstance(pack, DataDrivenRulePack)
        assert pack.settlement_date("XNYS", EQ, date(2026, 10, 2)) == date(2026, 10, 5)
        assert pack.settlement_date("XNYS", AssetClass.CRYPTO, date(2026, 10, 2)) is None

    def test_uk_t_plus_2(self, registry: RulePackRegistry) -> None:
        pack = registry.pack_for_exchange("XLON")
        assert isinstance(pack, DataDrivenRulePack)
        assert pack.settlement_date("XLON", EQ, date(2026, 10, 1)) == date(2026, 10, 5)

    def test_unknown_calendar_gives_no_settlement_date(self, registry: RulePackRegistry) -> None:
        pack = registry.pack_for_exchange("XNSE")
        assert isinstance(pack, DataDrivenRulePack)
        assert pack.settlement_date("XNSE", EQ, date(2027, 3, 1)) is None


def test_window_is_half_open() -> None:
    sched = SessionSchedule(
        ScheduleDef(id="x", holiday_coverage_years=frozenset({2026}),
                    sessions=(SessionDef(name="m", kind=SessionKind.CONTINUOUS, start=time(9), end=time(10)),)),
        "UTC",
    )  # fmt: skip
    assert sched.state_at(utc(2026, 6, 9, 9, 0))[0] is SessionState.CONTINUOUS
    assert sched.state_at(utc(2026, 6, 9, 10, 0))[0] is SessionState.CLOSED
    assert (
        sched.state_at(utc(2026, 6, 9, 10, 0) - timedelta(microseconds=1))[0]
        is SessionState.CONTINUOUS
    )
