"""Each remaining policy branch, one behaviour per test (complements the adversarial suite)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

from bot.core.enums import AssetClass, Mode, OptionType, OrderType, ProductType, Side
from bot.core.instruments import Instrument, InstrumentSpec, PriceBand
from bot.core.money import Money
from bot.core.orders import Order
from bot.core.ticks import TickTable
from bot.data.events import MarketEvent, StaticEventCalendar
from bot.markets import MarketState, RulePackRegistry
from bot.risk.decision import CheckOutcome
from bot.risk.limits import profile_limits
from bot.risk.sizing import KellyInputs
from bot.risk.state import MemoryStateStore
from tests.risk.harness import ADAPTER, NOW, Harness, aapl, nse_equity, quote_for, replace
from tests.samples import nifty_future


def other(symbol: str, **kw: object) -> InstrumentSpec:
    return aapl().model_copy(
        update={"instrument": aapl().instrument.model_copy(update={"symbol": symbol, **kw})}
    )


class TestUniverse:
    def test_blacklist_whitelist_tradable_and_min_adv(self, h: Harness) -> None:
        h.rewrite_limits(
            profile_limits("balanced").model_copy(
                update={"instrument_blacklist": frozenset({"XNAS:AAPL"})}
            )
        )
        assert "blacklisted" in h.evaluate().reason
        h.rewrite_limits(
            profile_limits("balanced").model_copy(
                update={"instrument_whitelist": frozenset({"XNAS:MSFT"})}
            )
        )
        assert "whitelist" in h.evaluate().reason
        h.rewrite_limits(
            profile_limits("balanced").model_copy(update={"min_average_daily_volume": D(1_000_000)})
        )
        assert "below the minimum" in h.evaluate(ctx=h.ctx(adv=D(500_000))).reason
        assert "unknown" in h.evaluate(ctx=h.ctx(adv=None)).reason
        h.rewrite_limits(profile_limits("balanced"))
        untradable = aapl(is_tradable=False)
        assert "not tradable" in h.evaluate(h.signal(untradable), h.ctx(untradable)).reason

    def test_unknown_calendar(self, h: Harness) -> None:
        when = datetime(2027, 3, 2, 5, 0, tzinfo=UTC)
        h.at(when)
        spec = nse_equity()
        q = quote_for(spec, last="2500.00", at=when)
        d = h.evaluate(
            h.signal(spec, entry_price=D("2500.00"), stop_price=D("2450.00"), target_price=D(2600)),
            h.ctx(
                spec,
                quote=q,
                freshness=h.guard.evaluate(q, when),
                product=ProductType.CNC,
                atr=D(40),
            ),
        )
        assert not d.approved and "calendar unknown" in d.reason and d.fault


class TestStopAndSizing:
    def test_zero_stop(self, h: Harness) -> None:
        d = h.evaluate(
            h.signal(entry_price=D("10.00"), stop_price=D(0), target_price=D(20)),
            h.ctx(quote=quote_for(aapl(), last="10.00")),
        )
        assert d.rejected_by == "stop" and "zero" in d.reason

    def test_no_tick_size_for_the_stop(self, h: Harness) -> None:
        london = InstrumentSpec(
            instrument=Instrument(
                symbol="VOD", exchange="XLON", asset_class=AssetClass.EQUITY, currency="GBP"
            ),
            price_divisor=D(100),
        )
        h.fx.set_rate(
            __import__("bot.data.fx", fromlist=["FXRate"]).FXRate("GBP", "USD", D("1.27"), NOW, "t")
        )
        q = quote_for(london, last="72.50")
        d = h.evaluate(
            h.signal(
                london,
                entry_type=OrderType.MARKET,
                entry_price=None,
                stop_price=D("70.00"),
                target_price=D(80),
            ),
            h.ctx(london, quote=q, freshness=h.guard.evaluate(q, NOW), atr=D(2)),
        )
        assert d.rejected_by == "stop" and "no tick size" in d.reason

    def test_allocator_weight_above_one_is_a_fault(self, h: Harness) -> None:
        d = h.evaluate(ctx=h.ctx(allocator_weight=D("1.5")))
        assert d.rejected_by == "sizing" and d.fault

    def test_invalid_kelly_inputs_are_a_fault(self, h: Harness) -> None:
        d = h.evaluate(ctx=h.ctx(kelly=KellyInputs(D("1.5"), D(1))))
        assert d.rejected_by == "sizing" and d.fault

    def test_kelly_and_vol_target_reach_the_engine(self, h: Harness) -> None:
        d = h.evaluate(ctx=h.ctx(kelly=KellyInputs(D("0.505"), D(1))))
        assert (
            d.approved
            and d.sizing.limited_by == "kelly"
            and d.approved_order.request.quantity == D(27)
        )  # type: ignore[union-attr]

    def test_freeze_quantity_entry_is_approved_for_slicing(self, h: Harness) -> None:
        when = datetime(2026, 10, 1, 5, 0, tzinfo=UTC)
        h.at(when)
        spec = nifty_future()
        q = quote_for(spec, last="25000.00", at=when, spread="0.10")
        rich = (h.account(equity="10000000"),)
        d = h.evaluate(
            h.signal(
                spec, entry_price=D("25000.00"), stop_price=D("24000.00"), target_price=D(27000)
            ),
            h.ctx(
                spec,
                accounts=rich,
                quote=q,
                freshness=h.guard.evaluate(q, when),
                product=ProductType.NRML,
                atr=D(300),
                margin_estimator=lambda r: Money.of(100000, "INR"),
            ),
        )
        assert d.approved, d.reason
        approved = d.approved_order
        assert (
            approved is not None
            and approved.requires_slicing
            and approved.freeze_quantity == D(1800)
        )
        assert approved.request.quantity > D(1800) and approved.request.quantity % 75 == 0


class TestPortfolioCaps:
    def test_sector_cap(self, h: Harness) -> None:
        book = tuple(
            h.position(other(f"T{i}"), "70", "200", sector="tech") for i in range(2)
        )  # 2 x 14 %
        d = h.evaluate(ctx=h.ctx(book=book, sector="tech"))
        assert d.rejected_by == "exposure" and "sector tech" in d.reason
        assert h.evaluate(
            h.signal(strategy_id="b"), h.ctx(book=book, sector="energy", correlations=_Corr(D(0)))
        ).approved

    def test_currency_cap(self, h: Harness) -> None:
        h.rewrite_limits(
            profile_limits("balanced").model_copy(
                update={"currency_exposure_caps_pct": {"INR": D(10)}}
            )
        )
        inr = replace(
            h.position(nse_equity(), "400", "2500.00"), mark_price=D("2500.00")
        )  # 1M INR = 12 % in USD
        d = h.evaluate(ctx=h.ctx(book=(inr,), correlations=_Corr(D(0))))
        assert d.rejected_by == "exposure" and "INR exposure" in d.reason

    def test_pending_orders_rules(self, h: Harness) -> None:
        exits_only = (h.pending(aapl(), Side.SELL, "500", "190", reduce_only=True),)
        assert h.evaluate(
            ctx=h.ctx(pending=exits_only)
        ).approved  # reduce-only work adds no exposure
        req = h.pending(other("MSFT"), Side.BUY, "10", "400").order.request.model_copy(
            update={"order_type": OrderType.MARKET, "limit_price": None}
        )
        market = replace(
            h.pending(other("MSFT"), Side.BUY, "10", "400"),
            order=Order(request=req, created_at=NOW, updated_at=NOW),
        )
        d = h.evaluate(h.signal(strategy_id="m"), h.ctx(pending=(market,)))
        assert d.fault and "no price" in d.reason
        same = replace(
            market,
            spec=aapl(),
            order=Order(
                request=req.model_copy(update={"instrument": aapl().instrument}),
                created_at=NOW,
                updated_at=NOW,
            ),
        )
        assert h.evaluate(h.signal(strategy_id="n"), h.ctx(pending=(same,))).approved


class _Corr:
    def __init__(self, value: D | None) -> None:
        self.value = value

    def correlation(self, a: str, b: str) -> D | None:
        return self.value


class TestCorrelation:
    def book(self, h: Harness) -> tuple:  # type: ignore[type-arg]
        return (h.position(other("MSFT"), "70", "400"),)  # 28 % of equity

    def test_correlated_cluster_is_capped(self, h: Harness) -> None:
        d = h.evaluate(ctx=h.ctx(book=self.book(h), correlations=_Corr(D("0.9"))))
        assert d.rejected_by == "correlation" and "MSFT" in d.reason  # 28 % + 10.4 % > 35 %

    def test_uncorrelated_passes_and_unknown_follows_the_setting(self, h: Harness) -> None:
        assert h.evaluate(ctx=h.ctx(book=self.book(h), correlations=_Corr(D("0.1")))).approved
        assert (
            h.evaluate(h.signal(strategy_id="b"), h.ctx(book=self.book(h))).rejected_by
            == "correlation"
        )
        h.rewrite_limits(
            profile_limits("balanced").model_copy(update={"assume_correlated_when_unknown": False})
        )
        assert h.evaluate(h.signal(strategy_id="c"), h.ctx(book=self.book(h))).approved


class TestMarginAndCash:
    def future(self) -> InstrumentSpec:
        return InstrumentSpec(
            instrument=Instrument(
                symbol="MESZ6",
                exchange="XCME",
                asset_class=AssetClass.FUTURE,
                currency="USD",
                underlying="MES",
                expiry=date(2026, 12, 18),
            ),
            multiplier=D(5),
            tick_table=TickTable.flat("0.25"),
            allows_short=True,
        )

    def run(self, h: Harness, estimator: object, **kw: object):  # type: ignore[no-untyped-def]
        spec = self.future()
        q = quote_for(spec, last="1000.00", spread="0.25")  # 1 contract = 5,000 USD notional (5 %)
        return h.evaluate(
            h.signal(
                spec, entry_price=D("1000.00"), stop_price=D("920.00"), target_price=D(1100), **kw
            ),
            h.ctx(
                spec,
                quote=q,
                freshness=h.guard.evaluate(q, NOW),
                atr=D(20),
                product=ProductType.MARGIN,
                margin_estimator=estimator,
            ),
        )  # type: ignore[arg-type]

    def test_margin_paths(self, h: Harness) -> None:
        assert "no margin estimate available" in self.run(h, None).reason
        assert "returned no margin estimate" in self.run(h, lambda r: None, strategy_id="b").reason
        assert "cannot convert" in self.run(h, lambda r: Money.of(1, "JPY"), strategy_id="c").reason
        assert "exceeds" in self.run(h, lambda r: Money.of(90000, "USD"), strategy_id="d").reason
        ok = self.run(h, lambda r: Money.of(5000, "USD"), strategy_id="e")
        assert ok.approved and ok.check("cash_settlement").outcome is CheckOutcome.SKIPPED  # type: ignore[union-attr]

    def test_cash_reserves_working_buys_and_respects_buying_power(self, h: Harness) -> None:
        big_buy = (h.pending(other("MSFT"), Side.BUY, "200", "450"),)  # 90k reserved
        d = h.evaluate(ctx=h.ctx(pending=big_buy, correlations=_Corr(D(0))))
        assert d.rejected_by in ("cash_settlement", "exposure")
        assert (
            h.evaluate(ctx=h.ctx(accounts=(h.account(buying_power="5000"),))).rejected_by
            == "cash_settlement"
        )

    def test_missing_fee_data_uses_a_buffer(self, h: Harness) -> None:
        d = h.evaluate(ctx=h.ctx(trading_day=date(2027, 2, 1)))  # no US fee version then
        assert d.approved
        tight = h.evaluate(
            h.signal(strategy_id="t"),
            h.ctx(trading_day=date(2027, 2, 1), accounts=(h.account(cash="10500"),)),
        )
        assert tight.rejected_by == "cash_settlement"  # 10,414 notional + 1 % buffer > 10,500


class TestFatFingerAndEvents:
    def test_notional_and_adv_caps(self, h: Harness) -> None:
        h.rewrite_limits(
            profile_limits("balanced").model_copy(update={"max_order_notional_pct": D(10)})
        )
        assert "notional" in h.evaluate().reason
        h.rewrite_limits(profile_limits("balanced"))
        assert "average daily" in h.evaluate(ctx=h.ctx(adv=D(1000))).reason
        far = h.evaluate(
            h.signal(entry_price=D("199.35"), stop_price=D("190.35"), target_price=D(220))
        )
        assert far.rejected_by == "fat_finger" and "from the market" in far.reason

    def test_event_blackout(self, h: Harness) -> None:
        cal = StaticEventCalendar(
            [MarketEvent(name="CPI", ts=NOW + timedelta(minutes=20), markets=frozenset({"XNAS"}))]
        )
        d = h.evaluate(ctx=h.ctx(events=cal))
        assert d.rejected_by == "event_blackout" and "CPI" in d.reason
        far_away = StaticEventCalendar(
            [MarketEvent(name="CPI", ts=NOW + timedelta(hours=3), markets=frozenset({"XNAS"}))]
        )
        assert h.evaluate(h.signal(strategy_id="b"), h.ctx(events=far_away)).approved


class TestOptionsSingleLeg:
    def spec(self) -> InstrumentSpec:
        return InstrumentSpec(
            instrument=Instrument(
                symbol="AAPL261120C00190000",
                exchange="XCBO",
                asset_class=AssetClass.OPTION,
                currency="USD",
                underlying="AAPL",
                expiry=date(2026, 11, 20),
                strike=D(190),
                option_type=OptionType.CALL,
            ),
            multiplier=D(100),
            allows_short=True,
        )

    def ctx(self, h: Harness, **kw: object):  # type: ignore[no-untyped-def]
        q = quote_for(self.spec(), last="5.00", spread="0.05")
        return h.ctx(self.spec(), quote=q, freshness=h.guard.evaluate(q, NOW), atr=D(1), **kw)

    def test_long_option_needs_opt_in_and_naked_short_is_refused(self, h: Harness) -> None:
        sig = h.signal(self.spec(), entry_price=D("5.00"), stop_price=D("3.00"), target_price=D(9))
        assert "opted into options" in h.evaluate(sig, self.ctx(h)).reason
        d = h.evaluate(sig, self.ctx(h, options_opt_in=True))
        assert d.approved and d.approved_order.request.quantity == D(2)  # type: ignore[union-attr]
        assert d.check("margin").outcome is CheckOutcome.SKIPPED  # type: ignore[union-attr]
        short = h.signal(
            self.spec(),
            side=Side.SELL,
            entry_price=D("5.00"),
            stop_price=D("7.00"),
            target_price=D(1),
            strategy_id="s",
        )
        refused = h.evaluate(
            short, self.ctx(h, options_opt_in=True, margin_estimator=lambda r: Money.of(100, "USD"))
        )
        assert refused.rejected_by == "options" and "naked" in refused.reason


class TestShadowAndMisc:
    def test_shadow_mode_never_issues_orders(
        self, tmp_path: Path, registry: RulePackRegistry
    ) -> None:
        h = Harness(tmp_path, registry, mode=Mode.SHADOW)
        d = h.evaluate()
        assert not d.approved and d.shadow_would_approve is True and d.approved_orders == ()
        assert "shadow" in d.reason
        rejected = h.evaluate(h.signal(stop_price=D("170")))
        assert rejected.shadow_would_approve is False
        h.journal.dispose()

    def test_prolonged_outage_alerts_without_blocking(self, h: Harness) -> None:
        h.system.heartbeats.register(
            "slow-feed", max_silence=timedelta(minutes=5), prolonged_after=timedelta(seconds=5)
        )
        h.system.heartbeats.beat("slow-feed", NOW - timedelta(seconds=30))
        assert h.evaluate().approved
        assert "risk.heartbeat.prolonged" in h.system.alerts.codes()  # type: ignore[attr-defined]

    def test_equity_must_be_positive_and_spec_revalidated(self, h: Harness) -> None:
        assert (
            "not positive"
            in h.evaluate(ctx=h.ctx(accounts=(h.account(equity="0", cash="0"),))).reason
        )
        broken = InstrumentSpec.model_construct(
            **{**dict(aapl()), "freeze_quantity": D("0.5"), "lot_size": D(1)}
        )
        d = h.evaluate(ctx=replace(h.ctx(), spec=broken))
        assert d.rejected_by == "inputs" and "instrument spec" in d.reason

    def test_ramp_state_persist_failure_alerts_but_keeps_the_approval(
        self, tmp_path: Path, registry: RulePackRegistry
    ) -> None:
        store = MemoryStateStore()
        h = Harness(tmp_path, registry, mode=Mode.LIVE, store=store)
        assert h.evaluate().approved
        store.fail_writes = True
        d = h.evaluate(h.signal(strategy_id="new"), h.ctx())
        assert d.approved
        assert "risk.state.ramp_up" in h.system.alerts.codes()  # type: ignore[attr-defined]
        h.journal.dispose()

    def test_marketable_limit(self, h: Harness) -> None:
        eng = h.engine
        q = quote_for(aapl(), last="100.00")
        assert eng.marketable_limit(aapl(), MarketState(as_of=NOW), Side.SELL, q) == D("98.00")
        assert eng.marketable_limit(aapl(), MarketState(as_of=NOW), Side.BUY, q) == D("102.00")
        band = MarketState(as_of=NOW, price_band=PriceBand(lower=D("95.001"), upper=D("105")))
        assert eng.marketable_limit(aapl(), band, Side.SELL, q) == D(
            "95.01"
        )  # inside the band, on tick
        assert eng.marketable_limit(aapl(), MarketState(as_of=NOW), Side.SELL, None) is None
        foreign = other("X", exchange="XTAI")
        assert eng.marketable_limit(foreign, MarketState(as_of=NOW), Side.SELL, q) is None
        no_tick = InstrumentSpec(
            instrument=Instrument(
                symbol="VOD", exchange="XLON", asset_class=AssetClass.EQUITY, currency="GBP"
            )
        )
        assert eng.marketable_limit(
            no_tick, MarketState(as_of=NOW), Side.BUY, quote_for(no_tick, "70")
        ) == D("71.40")

    def test_decision_check_lookup(self, h: Harness) -> None:
        d = h.evaluate()
        assert d.check("nonexistent") is None and d.check("sizing") is not None
        assert h.ctx().account("nobody") is None and h.ctx().position_quantity("XNAS:AAPL") == 0
        assert ADAPTER == "alpaca"
