"""Data layer: freshness (#12), instrument master (#6), FX (#19), corporate actions (#20),
calendars (#22), event calendar, Parquet cache with gap detection/repair."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from bot.core.clock import FixedClock
from bot.core.config import MarketDataConfig
from bot.core.enums import AssetClass, Timeframe
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.market import Bar, Quote
from bot.core.money import CurrencyMismatchError, Money
from bot.core.secrets import ChainSecrets, EnvSecrets, MissingSecretError
from bot.data import (
    ActionType,
    BarCache,
    CachedHistory,
    CalendarService,
    CorporateAction,
    CorporateActionMonitor,
    EventImpact,
    FreshnessGuard,
    FreshnessStatus,
    FXRate,
    FXService,
    InstrumentMaster,
    MarketEvent,
    MissingFXRateError,
    StaleFXRateError,
    StaticEventCalendar,
    adjust_bars,
    adjust_position_quantity,
    adjust_stop,
)
from bot.data.events import active_blackout
from bot.data.freshness import seconds_to_timedelta
from bot.data.market_data import detect_gaps, expected_bar_starts
from bot.data.sources import FMPSource, TrueDataSource
from bot.markets import RulePackRegistry
from bot.markets.pack import DataDrivenRulePack
from bot.markets.schedule import Coverage
from tests import samples

NOW = datetime(2026, 10, 1, 4, 30, tzinfo=UTC)


def quote(key: str = "XNSE:X", *, exch: datetime = NOW, recv: datetime | None = None) -> Quote:
    return Quote(instrument_key=key, last=D(100), exchange_ts=exch, receive_ts=recv or exch)


class TestFreshnessGuardBug12:
    def test_fresh_stale_future(self) -> None:
        guard = FreshnessGuard(timedelta(seconds=5))
        assert guard.evaluate(quote(), NOW + timedelta(seconds=4)).tradeable
        stale = guard.evaluate(quote(), NOW + timedelta(seconds=6))
        assert stale.status is FreshnessStatus.STALE and not stale.tradeable
        future = guard.evaluate(quote(exch=NOW + timedelta(seconds=30)), NOW)
        assert future.status is FreshnessStatus.FUTURE
        assert guard.evaluate(
            quote(exch=NOW + timedelta(seconds=1)), NOW
        ).tradeable  # within tolerance

    def test_both_timestamps_count(self) -> None:
        guard = FreshnessGuard(timedelta(seconds=5))
        # exchange_ts recent but receive_ts old (feed silently stalled) -> stale
        q = quote(exch=NOW, recv=NOW - timedelta(seconds=30))
        assert guard.evaluate(q, NOW + timedelta(seconds=1)).status is FreshnessStatus.STALE
        # old exchange_ts delivered just now (snapshot of an illiquid name) -> stale
        q2 = quote(exch=NOW - timedelta(seconds=60), recv=NOW)
        assert guard.evaluate(q2, NOW).status is FreshnessStatus.STALE

    def test_tracker_marks_untradeable_until_fresh_data_arrives(self) -> None:
        guard = FreshnessGuard(timedelta(seconds=5))
        assert guard.check("XNSE:X", NOW).status is FreshnessStatus.NO_DATA
        assert not guard.is_tradeable("XNSE:X", NOW)
        guard.on_quote(quote())
        assert guard.is_tradeable("XNSE:X", NOW + timedelta(seconds=2))
        assert not guard.is_tradeable("XNSE:X", NOW + timedelta(seconds=10))  # went stale with time
        assert [r.instrument_key for r in guard.untradeable(NOW + timedelta(seconds=10))] == [
            "XNSE:X"
        ]
        guard.on_quote(quote(exch=NOW + timedelta(seconds=10)))  # fresh quote restores trading
        assert guard.is_tradeable("XNSE:X", NOW + timedelta(seconds=11))
        guard.on_quote(quote())  # an older quote arriving late must not regress state
        assert guard.is_tradeable("XNSE:X", NOW + timedelta(seconds=11))

    def test_per_exchange_override_and_config(self) -> None:
        cfg = MarketDataConfig(stale_quote_seconds=D(5), stale_quote_overrides={"XNSE": D("1.5")})
        guard = FreshnessGuard.from_config(cfg)
        assert guard.limit_for("XNSE") == timedelta(seconds=1, milliseconds=500)
        assert guard.limit_for("xnys") == timedelta(seconds=5)
        assert not guard.evaluate(quote(), NOW + timedelta(seconds=2), "XNSE").tradeable
        assert guard.evaluate(quote(), NOW + timedelta(seconds=2), "XNYS").tradeable
        assert seconds_to_timedelta(D("0.25")) == timedelta(milliseconds=250)


class FakeSource:
    def __init__(self, specs: list[InstrumentSpec], name: str = "zerodha") -> None:
        self.name, self.specs, self.calls, self.fail = name, specs, 0, False

    async def fetch(self) -> list[InstrumentSpec]:
        self.calls += 1
        if self.fail:
            raise ConnectionError("broker down")
        return self.specs


class TestInstrumentMasterBug6:
    TODAY = date(2026, 10, 1)

    def master(self, tmp_path: Path, clock: FixedClock | None = None) -> InstrumentMaster:
        return InstrumentMaster(
            tmp_path / "im", max_age=timedelta(hours=24), clock=clock or FixedClock(NOW)
        )

    async def test_refresh_lookup_and_no_redundant_download(self, tmp_path: Path) -> None:
        specs = [samples.nse_equity(), samples.nifty_future()]
        source, master = FakeSource(specs), self.master(tmp_path)
        result = await master.refresh(source, today=self.TODAY)
        assert result.ok and result.count == 2 and source.calls == 1
        assert master.get("XNSE:RELIANCE") == samples.nse_equity()
        assert master.by_token("zerodha", "738561").key == "XNSE:RELIANCE"  # type: ignore[union-attr]
        assert [s.key for s in master.by_isin("INE002A01018")] == ["XNSE:RELIANCE"]
        assert [s.key for s in master.find("NIFTY26OCTFUT", "xnse")] == ["XNSE:NIFTY26OCTFUT"]
        assert master.get("XNSE:NOPE") is None and len(master) == 2
        again = await master.refresh(source, today=self.TODAY)
        assert again.detail == "already up to date" and source.calls == 1
        forced = await master.refresh(source, today=self.TODAY, force=True)
        assert forced.ok and source.calls == 2

    async def test_lot_size_change_is_picked_up_the_next_day(self, tmp_path: Path) -> None:
        old = samples.nifty_future()
        new = old.model_copy(update={"lot_size": D(65), "freeze_quantity": D(1950)})
        master = self.master(tmp_path)
        await master.refresh(FakeSource([old]), today=self.TODAY)
        assert master.get(old.key).lot_size == D(75)  # type: ignore[union-attr]
        await master.refresh(FakeSource([new]), today=self.TODAY + timedelta(days=1))
        assert master.get(old.key).lot_size == D(65)  # type: ignore[union-attr]

    async def test_status_flags_missing_and_stale_files(self, tmp_path: Path) -> None:
        clock = FixedClock(NOW)
        master = self.master(tmp_path, clock)
        status = master.status(["zerodha"])
        assert not status.ok and status.missing == ["zerodha"]
        await master.refresh(FakeSource([samples.nse_equity()]), today=self.TODAY)
        assert master.status(["zerodha"], today=self.TODAY).ok
        assert master.status(["zerodha", "ibkr"]).missing == ["ibkr"]
        clock.advance(timedelta(hours=30))
        stale = master.status(["zerodha"])
        assert not stale.ok and stale.stale == ["zerodha"]
        assert not master.status(["zerodha"], today=self.TODAY + timedelta(days=1)).ok  # wrong day

    async def test_failed_refresh_keeps_yesterdays_file_and_reports_it(
        self, tmp_path: Path
    ) -> None:
        clock = FixedClock(NOW)
        master = self.master(tmp_path, clock)
        source = FakeSource([samples.nse_equity()])
        await master.refresh(source, today=self.TODAY)
        clock.advance(timedelta(hours=30))
        source.fail = True
        result = await master.refresh(source, today=self.TODAY + timedelta(days=1))
        assert not result.ok and "broker down" in result.detail
        assert master.get("XNSE:RELIANCE") is not None  # still usable...
        assert not master.status(["zerodha"]).ok  # ...but preflight must block trading
        source.specs = []
        source.fail = False
        assert not (
            await master.refresh(source, today=self.TODAY + timedelta(days=1))
        ).ok  # empty file

    async def test_restart_loads_cached_snapshot_and_survives_corruption(
        self, tmp_path: Path
    ) -> None:
        source = FakeSource([samples.nse_equity()])
        await self.master(tmp_path).refresh(source, today=self.TODAY)
        fresh = self.master(tmp_path)
        assert fresh.load_cached("zerodha") and fresh.get("XNSE:RELIANCE") is not None
        assert not fresh.load_cached("unknown-broker")
        (tmp_path / "im" / "zerodha" / "2026-10-02.json").write_text("{corrupt")
        again = self.master(tmp_path)
        assert again.load_cached("zerodha") and again.get("XNSE:RELIANCE") is not None  # falls back


class TestFXBug19:
    def service(self, clock: FixedClock, base: str = "INR") -> FXService:
        fx = FXService(base, max_age=timedelta(seconds=60), clock=clock)
        fx.set_rate(FXRate("USD", "INR", D("83.25"), clock.now(), "test"))
        fx.set_rate(FXRate("EUR", "USD", D("1.08"), clock.now(), "test"))
        return fx

    def test_conversion_is_the_only_way_to_change_currency(self) -> None:
        clock = FixedClock(NOW)
        fx = self.service(clock)
        usd = Money.of(100, "USD")
        with pytest.raises(CurrencyMismatchError):
            usd + Money.of(1, "INR")
        assert fx.to_base(usd) == Money.of("8325", "INR")
        assert fx.convert(Money.of(100, "INR"), "INR") == Money.of(100, "INR")
        back = fx.convert(Money.of("8325", "INR"), "USD")  # inverse rate: full precision, 28 digits
        assert abs(back.amount - D(100)) < D("1e-20") and back.rounded() == Money.of(100, "USD")

    def test_triangulation_through_pivot(self) -> None:
        fx = self.service(FixedClock(NOW))
        assert fx.rate("EUR", "INR") == D("1.08") * D("83.25")
        assert fx.rate("INR", "EUR") == D(1) / D("83.25") * (D(1) / D("1.08"))

    def test_stale_rate_is_refused_like_a_stale_quote(self) -> None:
        clock = FixedClock(NOW)
        fx = self.service(clock)
        clock.advance(timedelta(seconds=61))
        with pytest.raises(StaleFXRateError):
            fx.to_base(Money.of(1, "USD"))
        fx.set_rate(FXRate("USD", "INR", D("83.30"), clock.now(), "test"))
        assert fx.to_base(Money.of(1, "USD")) == Money.of("83.30", "INR")
        with pytest.raises(
            StaleFXRateError
        ):  # EUR leg is still old: a cross is as stale as its oldest leg
            fx.rate("EUR", "INR")

    def test_missing_pair_and_bad_rates(self) -> None:
        fx = self.service(FixedClock(NOW))
        with pytest.raises(MissingFXRateError):
            fx.rate("JPY", "INR")
        with pytest.raises(ValueError):
            FXRate("USD", "INR", D(0), NOW, "x")
        with pytest.raises(ValueError):
            FXRate("USD", "INR", D(1), datetime(2026, 1, 1), "x")  # noqa: DTZ001

    async def test_refresh_from_source(self) -> None:
        clock = FixedClock(NOW)
        fx = FXService("USD", clock=clock)

        class Source:
            name = "fake"

            async def fetch(self, pairs: list[tuple[str, str]]) -> list[FXRate]:
                return [FXRate(b, q, D("2"), clock.now(), self.name) for b, q in pairs]

        assert await fx.refresh(Source(), [("GBP", "USD")]) == 1
        assert fx.rate("GBP", "USD") == D(2)


def bar(key: str, ts: datetime, close: str, vol: str = "1000", tf: Timeframe = Timeframe.D1) -> Bar:
    c = D(close)
    return Bar(instrument_key=key, timeframe=tf, open=c, high=c, low=c, close=c, volume=D(vol),
               exchange_ts=ts, receive_ts=ts)  # fmt: skip


class TestCorporateActionsBug20:
    KEY = "XNSE:RELIANCE"
    EX = datetime(2026, 10, 5, 3, 45, tzinfo=UTC)

    def action(self, **kw: object) -> CorporateAction:
        base: dict[str, object] = dict(
            instrument_key=self.KEY, action_type=ActionType.SPLIT, ex_date=date(2026, 10, 5),
            effective_ts=self.EX, ratio_new=D(2), ratio_old=D(1),
        )  # fmt: skip
        base.update(kw)
        return CorporateAction(**base)  # type: ignore[arg-type]

    def history(self) -> list[Bar]:
        return [bar(self.KEY, self.EX - timedelta(days=d), str(100 - d * 2)) for d in (3, 2, 1)] + [
            bar(self.KEY, self.EX, "50"),
            bar(self.KEY, self.EX + timedelta(days=1), "51"),
        ]

    def test_split_back_adjusts_prices_and_volume(self) -> None:
        original = self.history()
        adjusted = adjust_bars(original, [self.action()])
        assert [b.close for b in adjusted] == [D(47), D(48), D(49), D(50), D(51)]  # no 50% "crash"
        assert [b.volume for b in adjusted] == [D(2000)] * 3 + [D(1000)] * 2
        assert original[0].close == D(94)  # input untouched
        pre = original[2]
        assert pre.close * pre.volume == adjusted[2].close * adjusted[2].volume  # value preserved

    def test_bonus_dividend_and_rights(self) -> None:
        bonus = self.action(action_type=ActionType.BONUS, ratio_new=D(1), ratio_old=D(1))
        assert bonus.quantity_factor == D(2) and bonus.price_factor() == D("0.5")
        bonus_3_for_2 = self.action(action_type=ActionType.BONUS, ratio_new=D(3), ratio_old=D(2))
        assert bonus_3_for_2.quantity_factor == D("2.5")
        div = self.action(
            action_type=ActionType.DIVIDEND, ratio_new=None, ratio_old=None, cash_amount=D(2)
        )
        adjusted = adjust_bars(self.history(), [div])
        assert adjusted[2].close == D(96)  # previous close 98 minus the 2 dividend
        assert adjusted[3].close == D(50)  # from ex-date on: unchanged
        assert adjusted[2].volume == D(1000)  # dividends do not change volume
        rights = self.action(action_type=ActionType.RIGHTS, ratio_new=None, ratio_old=None,
                             price_factor_override=D("0.97"))  # fmt: skip
        assert rights.price_factor() == D("0.97") and rights.quantity_factor == D(1)

    def test_stop_and_quantity_follow_the_split(self) -> None:
        act = self.action()
        assert adjust_stop(D("95"), act) == D(
            "47.5"
        )  # unadjusted 95 would sit above the new ~50 price
        assert adjust_position_quantity(D(10), act) == D(20)
        assert adjust_position_quantity(D(10), self.action(ratio_new=D(1), ratio_old=D(5))) == D(
            2
        )  # reverse

    def test_unrelated_instruments_and_future_actions_are_ignored(self) -> None:
        other = self.action(instrument_key="XNSE:TCS")
        assert [b.close for b in adjust_bars(self.history(), [other])] == [
            D(94),
            D(96),
            D(98),
            D(50),
            D(51),
        ]
        later = self.action(effective_ts=self.EX + timedelta(days=30))
        assert len(adjust_bars(self.history(), [later])) == 5

    def test_two_actions_compound(self) -> None:
        bars = [
            bar(self.KEY, self.EX - timedelta(days=10), "400"),
            bar(self.KEY, self.EX + timedelta(days=10), "50"),
        ]
        second = self.action(effective_ts=self.EX + timedelta(days=5), ex_date=date(2026, 10, 10))
        adjusted = adjust_bars(bars, [self.action(), second])
        assert adjusted[0].close == D(100)  # two 2-for-1 splits -> /4

    def test_validation(self) -> None:
        with pytest.raises(ValueError):
            self.action(ratio_new=None)
        with pytest.raises(ValueError):
            self.action(action_type=ActionType.DIVIDEND, ratio_new=None, ratio_old=None)
        with pytest.raises(ValueError):
            self.action(action_type=ActionType.RIGHTS, ratio_new=None, ratio_old=None)
        div = self.action(
            action_type=ActionType.DIVIDEND, ratio_new=None, ratio_old=None, cash_amount=D(200)
        )
        with pytest.raises(ValueError):
            div.price_factor(D(100))
        with pytest.raises(ValueError):
            div.price_factor(None)

    def test_monitor_emits_once_and_notifies_subscribers(self) -> None:
        monitor, seen = CorporateActionMonitor(), []
        monitor.subscribe(seen.append)
        first = monitor.process([self.action()])
        assert len(first) == 1 and "adjust stops" in first[0].detail
        assert monitor.process([self.action()]) == [] and len(seen) == 1


class TestCalendarsBug22:
    def test_preflight_verification_of_todays_session(self, registry: RulePackRegistry) -> None:
        service = CalendarService(registry)
        check = service.check_session("XNSE", AssetClass.EQUITY, NOW)
        assert check.ok and not check.approximate and check.coverage is Coverage.PACK
        holiday = service.check_session(
            "XNSE", AssetClass.EQUITY, datetime(2026, 10, 2, 5, tzinfo=UTC)
        )
        assert holiday.ok and holiday.state.value == "closed"

    def test_unknown_year_blocks_and_baseline_is_flagged_approximate(
        self, registry: RulePackRegistry
    ) -> None:
        service = CalendarService(registry)
        unknown = service.check_session(
            "XNSE", AssetClass.EQUITY, datetime(2027, 3, 2, 5, tzinfo=UTC)
        )
        assert not unknown.ok and "update the rule data" in unknown.detail
        approx = service.check_session(
            "XNYS", AssetClass.EQUITY, datetime(2027, 3, 2, 15, tzinfo=UTC)
        )
        assert approx.ok and approx.approximate and approx.coverage is Coverage.BASELINE
        assert not service.check_session("XTAI", AssetClass.EQUITY, NOW).ok

    def test_exchange_calendars_baseline_adapter(self) -> None:
        from bot.data.calendars import exchange_calendars_factory

        nyse = exchange_calendars_factory("XNYS")
        assert nyse is not None
        assert nyse.is_session(date(2026, 11, 26)) is False  # Thanksgiving
        assert nyse.is_session(date(2026, 11, 27)) is True
        assert nyse.early_close(date(2026, 11, 27)).hour == 13  # type: ignore[union-attr]
        assert nyse.early_close(date(2026, 11, 30)) is None
        assert nyse.is_session(date(2040, 1, 2)) is None  # outside range: unknown, not closed
        assert exchange_calendars_factory("NOT_A_CALENDAR") is None

    def test_service_trading_day_lookup(self, registry: RulePackRegistry) -> None:
        service = CalendarService(registry)
        assert service.is_trading_day("XNSE", AssetClass.EQUITY, date(2026, 10, 1)) is True
        assert service.is_trading_day("XNSE", AssetClass.EQUITY, date(2026, 10, 2)) is False
        assert service.is_trading_day("XTAI", AssetClass.EQUITY, date(2026, 10, 2)) is None


class TestEventCalendar:
    FOMC = MarketEvent(
        name="FOMC",
        ts=datetime(2026, 10, 28, 18, 0, tzinfo=UTC),
        markets=frozenset({"XNYS", "XNAS"}),
    )
    CPI = MarketEvent(name="India CPI", ts=datetime(2026, 10, 12, 10, 0, tzinfo=UTC), markets=frozenset({"XNSE"}),
                      impact=EventImpact.MEDIUM)  # fmt: skip
    EARN = MarketEvent(name="AAPL earnings", ts=datetime(2026, 10, 29, 20, 0, tzinfo=UTC),
                       instrument_keys=frozenset({"XNAS:AAPL"}))  # fmt: skip

    def test_filters(self) -> None:
        cal = StaticEventCalendar([self.EARN, self.FOMC, self.CPI])
        wide = (datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 11, 30, tzinfo=UTC))
        # instrument-specific events (earnings) are not market-wide and are excluded without a key
        assert [e.name for e in cal.events_between(*wide)] == ["FOMC"]
        with_low = cal.events_between(*wide, min_impact=EventImpact.LOW)
        assert next(e.name for e in with_low) == "India CPI"
        assert cal.events_between(*wide, exchange="XNSE") == []  # CPI is MEDIUM; FOMC is US-only
        nse = cal.events_between(*wide, exchange="XNSE", min_impact=EventImpact.LOW)
        assert "India CPI" in [e.name for e in nse] and "FOMC" not in [e.name for e in nse]
        aapl = cal.events_between(*wide, instrument_key="XNAS:AAPL")
        assert "AAPL earnings" in [e.name for e in aapl]
        assert "AAPL earnings" not in [
            e.name for e in cal.events_between(*wide, instrument_key="XNAS:MSFT")
        ]

    def test_blackout_window(self) -> None:
        cal = StaticEventCalendar([self.FOMC])
        kw = dict(before=timedelta(minutes=30), after=timedelta(minutes=15), exchange="XNYS")
        assert active_blackout(cal, self.FOMC.ts - timedelta(minutes=31), **kw) is None  # type: ignore[arg-type]
        assert active_blackout(cal, self.FOMC.ts - timedelta(minutes=29), **kw) == self.FOMC  # type: ignore[arg-type]
        assert active_blackout(cal, self.FOMC.ts + timedelta(minutes=14), **kw) == self.FOMC  # type: ignore[arg-type]
        assert active_blackout(cal, self.FOMC.ts + timedelta(minutes=16), **kw) is None  # type: ignore[arg-type]
        assert (
            active_blackout(
                cal,
                self.FOMC.ts,
                before=timedelta(minutes=30),
                after=timedelta(minutes=15),
                exchange="XNSE",
            )
            is None
        )

    def test_yaml_file(self, tmp_path: Path) -> None:
        f = tmp_path / "events.yaml"
        f.write_text(
            "events:\n  - name: Union Budget\n    category: budget\n    ts: 2027-02-01T05:30:00+00:00\n"
            "    markets: [XNSE, XBOM]\n    impact: 3\n"
        )
        cal = StaticEventCalendar.from_yaml(f)
        found = cal.events_between(
            datetime(2027, 1, 1, tzinfo=UTC), datetime(2027, 3, 1, tzinfo=UTC), exchange="XNSE"
        )
        assert found[0].name == "Union Budget" and found[0].impact is EventImpact.HIGH


class ScriptedSource:
    name = "scripted"

    def __init__(self, bars: list[Bar]) -> None:
        self.bars, self.requests = bars, []

    async def history(
        self, instrument: Instrument, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        self.requests.append((start, end))
        return [b for b in self.bars if start <= b.exchange_ts < end]

    async def latest_quote(self, instrument: Instrument) -> Quote | None:
        return None


class TestMarketDataCache:
    spec = samples.nse_equity()
    key = spec.key
    day_start = datetime(2026, 10, 1, 0, tzinfo=UTC)
    day_end = datetime(2026, 10, 1, 23, tzinfo=UTC)

    def pack(self, registry: RulePackRegistry) -> DataDrivenRulePack:
        pack = registry.pack_for_exchange("XNSE")
        assert isinstance(pack, DataDrivenRulePack)
        return pack

    def session_bars(
        self, registry: RulePackRegistry, *, tf: Timeframe = Timeframe.M5
    ) -> list[Bar]:
        starts = expected_bar_starts(self.pack(registry), "XNSE", AssetClass.EQUITY, tf,
                                     start=self.day_start, end=self.day_end)  # fmt: skip
        assert starts is not None
        return [bar(self.key, s, str(1000 + i), tf=tf) for i, s in enumerate(starts)]

    def test_expected_bars_follow_the_exchange_schedule(self, registry: RulePackRegistry) -> None:
        bars = self.session_bars(registry)
        assert len(bars) == 75  # 09:15-15:30 IST in 5-minute bars
        assert bars[0].exchange_ts == datetime(2026, 10, 1, 3, 45, tzinfo=UTC)
        assert bars[-1].exchange_ts == datetime(2026, 10, 1, 9, 55, tzinfo=UTC)
        holiday = expected_bar_starts(self.pack(registry), "XNSE", AssetClass.EQUITY, Timeframe.M5,
                                      start=datetime(2026, 10, 2, 0, tzinfo=UTC), end=datetime(2026, 10, 2, 23, tzinfo=UTC))  # fmt: skip
        assert holiday == []  # a holiday is not a gap
        unknown = expected_bar_starts(self.pack(registry), "XNSE", AssetClass.EQUITY, Timeframe.M5,
                                      start=datetime(2027, 3, 2, 0, tzinfo=UTC), end=datetime(2027, 3, 2, 23, tzinfo=UTC))  # fmt: skip
        assert unknown is None

    def test_parquet_roundtrip_is_exact_and_merges(
        self, tmp_path: Path, registry: RulePackRegistry
    ) -> None:
        cache = BarCache(tmp_path)
        bars = self.session_bars(registry)
        price = Bar(instrument_key=self.key, timeframe=Timeframe.M5, open=D("1234.567891234567"),
                    high=D("1234.567891234567"), low=D("1234.567891234567"), close=D("1234.567891234567"),
                    volume=D("0.000000000000000001"), exchange_ts=bars[0].exchange_ts, receive_ts=bars[0].receive_ts)  # fmt: skip
        assert cache.put(self.key, Timeframe.M5, bars[:10]) == 10
        assert (
            cache.put(self.key, Timeframe.M5, [price, *bars[5:20]]) == 20
        )  # overlap merged, newer wins
        loaded = cache.get(self.key, Timeframe.M5, self.day_start, self.day_end)
        assert len(loaded) == 20 and loaded[0] == price
        assert loaded[0].volume == D("1e-18")
        assert (
            cache.get(self.key, Timeframe.M5, self.day_end, self.day_end + timedelta(days=1)) == []
        )
        assert cache.get("XNSE:NOTHING", Timeframe.M5, self.day_start, self.day_end) == []
        with pytest.raises(ValueError):
            cache.put(self.key, Timeframe.M1, bars[:1])

    def test_gap_detection(self, registry: RulePackRegistry) -> None:
        bars = self.session_bars(registry)
        present = [*bars[:10], *bars[20:60], *bars[70:]]  # missing 10..19 and 60..69
        expected = [b.exchange_ts for b in bars]
        gaps = detect_gaps(present, expected, Timeframe.M5)
        assert [(g.missing_bars, g.start, g.end) for g in gaps] == [
            (10, bars[10].exchange_ts, bars[19].exchange_ts + timedelta(minutes=5)),
            (10, bars[60].exchange_ts, bars[69].exchange_ts + timedelta(minutes=5)),
        ]
        assert detect_gaps(bars, expected, Timeframe.M5) == []

    async def test_repair_fetches_only_the_missing_ranges(
        self, tmp_path: Path, registry: RulePackRegistry
    ) -> None:
        bars = self.session_bars(registry)
        source = ScriptedSource(bars)
        cache = BarCache(tmp_path)
        cache.put(self.key, Timeframe.M5, [*bars[:10], *bars[20:]])
        history = CachedHistory(source, cache, self.pack(registry))
        got, report = await history.get_bars(
            self.spec.instrument, Timeframe.M5, self.day_start, self.day_end
        )
        assert (
            len(got) == 75
            and report.gaps_found == 1
            and report.bars_added == 10
            and report.remaining == []
        )
        assert source.requests == [
            (bars[10].exchange_ts, bars[19].exchange_ts + timedelta(minutes=5))
        ]
        source.requests.clear()
        again, report2 = await history.get_bars(
            self.spec.instrument, Timeframe.M5, self.day_start, self.day_end
        )
        assert len(again) == 75 and report2.gaps_found == 0 and source.requests == []  # cache-only

    async def test_unrepairable_gap_is_reported(
        self, tmp_path: Path, registry: RulePackRegistry
    ) -> None:
        bars = self.session_bars(registry)
        source = ScriptedSource(
            [b for i, b in enumerate(bars) if not 30 <= i < 35]
        )  # source lacks them too
        history = CachedHistory(source, BarCache(tmp_path), self.pack(registry))
        got, report = await history.get_bars(
            self.spec.instrument, Timeframe.M5, self.day_start, self.day_end
        )
        assert len(got) == 70 and report.remaining[0].missing_bars == 5

    async def test_unknown_calendar_fetches_the_whole_range(
        self, tmp_path: Path, registry: RulePackRegistry
    ) -> None:
        start, end = datetime(2027, 3, 2, 0, tzinfo=UTC), datetime(2027, 3, 2, 23, tzinfo=UTC)
        ts = datetime(2027, 3, 2, 4, tzinfo=UTC)
        source = ScriptedSource([bar(self.key, ts, "1", tf=Timeframe.M5)])
        history = CachedHistory(source, BarCache(tmp_path), self.pack(registry))
        got, report = await history.get_bars(self.spec.instrument, Timeframe.M5, start, end)
        assert len(got) == 1 and report.bars_added == 1

    def test_daily_bars_one_per_trading_day(self, registry: RulePackRegistry) -> None:
        days = expected_bar_starts(self.pack(registry), "XNSE", AssetClass.EQUITY, Timeframe.D1,
                                   start=datetime(2026, 9, 28, tzinfo=UTC), end=datetime(2026, 10, 6, tzinfo=UTC))  # fmt: skip
        # Mon 28, Tue 29, Wed 30 Sep, Thu 1 Oct, (Fri 2 Oct holiday), Mon 5 Oct
        assert len(days or []) == 5


class TestExternalSourceStubs:
    def test_stubs_need_a_key_from_secrets_and_are_explicitly_unimplemented(self) -> None:
        inst = Instrument(
            symbol="AAPL", exchange="XNAS", asset_class=AssetClass.EQUITY, currency="USD"
        )
        empty = ChainSecrets([EnvSecrets({})])
        with pytest.raises(MissingSecretError):
            FMPSource(empty).api_key()
        keyed = ChainSecrets([EnvSecrets({"BOT_SECRET_TRUEDATA_API_KEY": "abcdef123456"})])
        source = TrueDataSource(keyed)
        assert source.api_key().reveal() == "abcdef123456" and "abcdef" not in repr(
            source.api_key()
        )
        with pytest.raises(NotImplementedError):
            import asyncio

            asyncio.run(source.latest_quote(inst))
