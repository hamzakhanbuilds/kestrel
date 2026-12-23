"""Rule-pack validation/normalisation on sample NSE equity, NSE index F&O, MCX, NYSE, Nasdaq, CME."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal as D

import pytest

from bot.core.enums import AssetClass, Mode, OrderType, ProductType, Side, TimeInForce
from bot.core.ids import new_client_order_id
from bot.core.instruments import Instrument, InstrumentSpec, PriceBand
from bot.core.orders import OrderRequest
from bot.core.ticks import TickTable
from bot.markets import (
    CircuitLock,
    MarketState,
    NormalizationError,
    RulePackRegistry,
    Violation,
    ViolationCode,
)
from bot.markets.fees import FeeRulesMissingError
from bot.markets.pack import DataDrivenRulePack
from tests import samples
from tests.samples import NOW, order

V = ViolationCode


def codes(violations: list[Violation]) -> set[ViolationCode]:
    return {v.code for v in violations}


def at(h: int, m: int, *, day: int = 1, month: int = 10) -> datetime:
    return datetime(2026, month, day, h, m, tzinfo=UTC)


def nse_state(**kw: object) -> MarketState:
    kw.setdefault("as_of", NOW)
    kw.setdefault("prev_close", D("1000"))
    return MarketState(**kw)  # type: ignore[arg-type]


class TestIndiaNseEquity:
    spec = samples.nse_equity()

    def validate(
        self, registry: RulePackRegistry, request: object, state: MarketState | None = None
    ) -> list[Violation]:
        return registry.validate(request, self.spec, state or nse_state())  # type: ignore[arg-type]

    def test_clean_order_passes(self, registry: RulePackRegistry) -> None:
        req = order(self.spec, limit_price="1000.00", quantity="10", product=ProductType.CNC)
        assert self.validate(registry, req) == []

    def test_tick_size_violation_and_safe_normalisation(self, registry: RulePackRegistry) -> None:
        pack = registry.pack_for_exchange("XNSE")
        assert pack is not None
        buy = order(self.spec, limit_price="1000.03", product=ProductType.CNC)
        assert codes(self.validate(registry, buy)) == {V.TICK_SIZE}
        assert pack.normalize(buy, self.spec).limit_price == D("1000.00")  # buyer never pays more
        sell = order(self.spec, side=Side.SELL, limit_price="1000.03", product=ProductType.MIS)
        assert pack.normalize(sell, self.spec).limit_price == D("1000.05")  # seller never gets less
        assert self.validate(registry, pack.normalize(buy, self.spec)) == []

    def test_circuit_band_from_spec_percent_and_prev_close(
        self, registry: RulePackRegistry
    ) -> None:
        pack = registry.pack_for_exchange("XNSE")
        assert pack is not None
        band = pack.price_band(self.spec, nse_state())
        assert band == PriceBand(lower=D("800.00"), upper=D("1200.00"))
        too_high = order(self.spec, limit_price="1250.00", product=ProductType.CNC)
        assert codes(self.validate(registry, too_high)) == {V.PRICE_BAND}
        clamped = pack.clamp_to_band(too_high, self.spec, nse_state())
        assert clamped.limit_price == D("1200.00")
        assert self.validate(registry, clamped) == []

    def test_clamp_never_moves_price_to_a_worse_level(self, registry: RulePackRegistry) -> None:
        pack = registry.pack_for_exchange("XNSE")
        assert pack is not None
        low_buy = order(self.spec, limit_price="700.00", product=ProductType.CNC)
        assert pack.clamp_to_band(low_buy, self.spec, nse_state()) == low_buy  # left for validate()
        assert codes(self.validate(registry, low_buy)) == {V.PRICE_BAND}
        low_sell = order(self.spec, side=Side.SELL, limit_price="700.00", product=ProductType.MIS)
        assert pack.clamp_to_band(low_sell, self.spec, nse_state()).limit_price == D("800.00")

    def test_circuit_band_tick_aligned(self, registry: RulePackRegistry) -> None:
        pack = registry.pack_for_exchange("XNSE")
        assert pack is not None
        band = pack.price_band(self.spec, nse_state(prev_close=D("333.33")))
        assert band is not None and band.lower == D("266.70") and band.upper == D("399.95")
        assert TickTable.flat("0.05").is_valid(band.lower) and TickTable.flat("0.05").is_valid(
            band.upper
        )

    def test_delivery_shorting_is_blocked_but_intraday_short_is_allowed(
        self, registry: RulePackRegistry
    ) -> None:
        cnc_short = order(self.spec, side=Side.SELL, limit_price="1000.00", product=ProductType.CNC)
        assert codes(self.validate(registry, cnc_short)) == {V.SHORT_NOT_ALLOWED}
        exit_ok = order(
            self.spec,
            side=Side.SELL,
            limit_price="1000.00",
            product=ProductType.CNC,
            reduce_only=True,
        )
        assert self.validate(registry, exit_ok) == []
        mis_short = order(self.spec, side=Side.SELL, limit_price="1000.00", product=ProductType.MIS)
        assert self.validate(registry, mis_short) == []

    def test_unshortable_instrument_blocks_even_mis_short(self, registry: RulePackRegistry) -> None:
        spec = self.spec.model_copy(update={"allows_short": False})
        req = order(spec, side=Side.SELL, limit_price="1000.00", product=ProductType.MIS)
        assert codes(registry.validate(req, spec, nse_state())) == {V.SHORT_NOT_ALLOWED}

    def test_mis_cutoff_before_broker_square_off(self, registry: RulePackRegistry) -> None:
        # square-off 15:20 IST, 10 min buffer -> no new MIS entries from 15:10 IST = 09:40Z
        entry = order(self.spec, limit_price="1000.00", product=ProductType.MIS)
        assert self.validate(registry, entry, nse_state(as_of=at(9, 39))) == []
        assert codes(self.validate(registry, entry, nse_state(as_of=at(9, 40)))) == {V.MIS_CUTOFF}
        exit_order = order(
            self.spec,
            side=Side.SELL,
            limit_price="1000.00",
            product=ProductType.MIS,
            reduce_only=True,
        )
        assert (
            self.validate(registry, exit_order, nse_state(as_of=at(9, 55))) == []
        )  # exits allowed
        cnc = order(self.spec, limit_price="1000.00", product=ProductType.CNC)
        assert self.validate(registry, cnc, nse_state(as_of=at(9, 40))) == []

    def test_broker_specific_square_off_is_configurable(self, registry: RulePackRegistry) -> None:
        pack = registry.pack_for_exchange("XNSE")
        assert isinstance(pack, DataDrivenRulePack)
        assert pack.mis_square_off("XNSE", "anybroker").strftime("%H:%M") == "15:20"  # type: ignore[union-attr]
        assert pack.mis_square_off("XNSE", None).strftime("%H:%M") == "15:20"  # type: ignore[union-attr]

    @pytest.mark.parametrize(
        ("when", "expected"),
        [
            (at(11, 0), V.SESSION_CLOSED),  # 16:30 IST
            (at(3, 0), V.SESSION_CLOSED),  # 08:30 IST
            (at(5, 0, day=2), V.SESSION_CLOSED),  # 2 Oct 2026 = holiday
            (at(5, 0, day=3), V.SESSION_CLOSED),  # Saturday
            (
                datetime(2027, 3, 2, 5, 0, tzinfo=UTC),
                V.CALENDAR_UNKNOWN,
            ),  # no calendar -> fail closed
        ],
    )
    def test_outside_session_is_rejected(
        self, registry: RulePackRegistry, when: datetime, expected: ViolationCode
    ) -> None:
        req = order(self.spec, limit_price="1000.00", product=ProductType.CNC)
        assert codes(self.validate(registry, req, nse_state(as_of=when, prev_close=None))) == {
            expected
        }

    def test_preopen_rejects_market_orders(self, registry: RulePackRegistry) -> None:
        req = order(
            self.spec, order_type=OrderType.MARKET, limit_price=None, product=ProductType.CNC
        )
        result = self.validate(registry, req, nse_state(as_of=at(3, 35)))
        assert codes(result) == {V.ORDER_TYPE_NOT_ALLOWED_IN_SESSION}
        limit = order(self.spec, limit_price="1000.00", product=ProductType.CNC)
        assert self.validate(registry, limit, nse_state(as_of=at(3, 35))) == []

    def test_product_rules(self, registry: RulePackRegistry) -> None:
        nrml = order(self.spec, limit_price="1000.00", product=ProductType.NRML)
        assert codes(self.validate(registry, nrml)) == {V.PRODUCT_NOT_ALLOWED}
        cash = order(self.spec, limit_price="1000.00", product=ProductType.CASH)
        assert codes(self.validate(registry, cash)) == {V.PRODUCT_NOT_ALLOWED}

    def test_halt_and_circuit_locks(self, registry: RulePackRegistry) -> None:
        buy = order(self.spec, limit_price="1000.00", product=ProductType.CNC)
        sell = order(
            self.spec,
            side=Side.SELL,
            limit_price="1000.00",
            product=ProductType.CNC,
            reduce_only=True,
        )
        assert codes(self.validate(registry, buy, nse_state(halted=True))) == {V.HALTED}
        upper = nse_state(circuit_lock=CircuitLock.UPPER)
        assert codes(self.validate(registry, buy, upper)) == {V.CIRCUIT_LOCK}
        assert self.validate(registry, sell, upper) == []
        lower = nse_state(circuit_lock=CircuitLock.LOWER)
        assert codes(self.validate(registry, sell, lower)) == {V.CIRCUIT_LOCK}

    def test_not_tradable_and_mismatch(self, registry: RulePackRegistry) -> None:
        spec = self.spec.model_copy(update={"is_tradable": False})
        req = order(spec, limit_price="1000.00", product=ProductType.CNC)
        assert codes(registry.validate(req, spec, nse_state())) == {V.NOT_TRADABLE}
        other = samples.nifty_future()
        assert codes(registry.validate(req, other, nse_state())) == {V.INSTRUMENT_MISMATCH}

    def test_fractional_quantity_rejected(self, registry: RulePackRegistry) -> None:
        req = order(self.spec, quantity="1.5", limit_price="1000.00", product=ProductType.CNC)
        assert {V.FRACTIONAL_NOT_ALLOWED, V.LOT_SIZE} <= codes(self.validate(registry, req))

    def test_violations_accumulate(self, registry: RulePackRegistry) -> None:
        req = order(self.spec, side=Side.SELL, limit_price="1250.03", product=ProductType.CNC)
        assert codes(self.validate(registry, req)) == {
            V.TICK_SIZE,
            V.PRICE_BAND,
            V.SHORT_NOT_ALLOWED,
        }

    def test_stop_price_is_tick_checked_and_normalised(self, registry: RulePackRegistry) -> None:
        pack = registry.pack_for_exchange("XNSE")
        assert pack is not None
        req = order(self.spec, side=Side.SELL, order_type=OrderType.STOP, limit_price=None,
                    stop_price="990.02", product=ProductType.MIS, reduce_only=True)  # fmt: skip
        assert codes(self.validate(registry, req)) == {V.TICK_SIZE}
        assert pack.normalize(req, self.spec).stop_price == D(
            "990.05"
        )  # stop fires earlier, not later


class TestIndiaIndexFnO:
    fut, opt = samples.nifty_future(), samples.nifty_option()

    def state(self, **kw: object) -> MarketState:
        return nse_state(prev_close=D("25000"), **kw)

    def test_freeze_quantity_and_lot_size(self, registry: RulePackRegistry) -> None:
        ok = order(self.fut, quantity="1800", limit_price="25000.00", product=ProductType.NRML)
        assert registry.validate(ok, self.fut, self.state()) == []
        over = order(self.fut, quantity="1875", limit_price="25000.00", product=ProductType.NRML)
        result = registry.validate(over, self.fut, self.state())
        assert codes(result) == {V.FREEZE_QUANTITY}
        assert result[0].details["freeze_quantity"] == "1800"
        odd = order(self.fut, quantity="100", limit_price="25000.00", product=ProductType.NRML)
        assert codes(registry.validate(odd, self.fut, self.state())) == {V.LOT_SIZE}

    def test_lot_rounding_goes_down_and_zero_lots_is_an_error(
        self, registry: RulePackRegistry
    ) -> None:
        pack = registry.pack_for_exchange("XNSE")
        assert pack is not None
        odd = order(self.fut, quantity="100", limit_price="25000.00", product=ProductType.NRML)
        assert pack.normalize(odd, self.fut).quantity == D(75)
        almost_two = order(
            self.fut, quantity="149", limit_price="25000.00", product=ProductType.NRML
        )
        assert pack.normalize(almost_two, self.fut).quantity == D(75)  # never rounds up
        tiny = order(self.fut, quantity="74", limit_price="25000.00", product=ProductType.NRML)
        with pytest.raises(NormalizationError) as err:
            pack.normalize(tiny, self.fut)
        assert err.value.violations[0].code is V.LOT_SIZE

    def test_static_and_dynamic_bands_intersect(self, registry: RulePackRegistry) -> None:
        pack = registry.pack_for_exchange("XNSE")
        assert pack is not None
        dynamic = PriceBand(lower=D("24000.00"), upper=D("26000.00"))
        band = pack.price_band(self.fut, self.state(price_band=dynamic))
        assert band == PriceBand(lower=D("24000.00"), upper=D("26000.00"))
        assert pack.price_band(self.fut, self.state()) == self.fut.price_band
        outside_dynamic = order(
            self.fut, quantity="75", limit_price="26500.00", product=ProductType.NRML
        )
        assert codes(
            registry.validate(outside_dynamic, self.fut, self.state(price_band=dynamic))
        ) == {V.PRICE_BAND}
        assert (
            registry.validate(outside_dynamic, self.fut, self.state()) == []
        )  # inside the static band

    def test_derivative_products_and_shorting(self, registry: RulePackRegistry) -> None:
        cnc = order(self.opt, limit_price="100.00", quantity="75", product=ProductType.CNC)
        assert codes(registry.validate(cnc, self.opt, self.state())) == {V.PRODUCT_NOT_ALLOWED}
        short = order(
            self.opt, side=Side.SELL, limit_price="100.00", quantity="75", product=ProductType.NRML
        )
        assert registry.validate(short, self.opt, self.state()) == []  # F&O shorting is allowed

    def test_fut_fee_segments(self, registry: RulePackRegistry) -> None:
        pack = registry.pack_for_exchange("XNSE")
        assert isinstance(pack, DataDrivenRulePack)
        assert pack.segment_for(self.fut, ProductType.NRML) == "equity_futures"
        assert pack.segment_for(self.opt, ProductType.NRML) == "equity_options"
        assert pack.segment_for(samples.nse_equity(), ProductType.CNC) == "equity_delivery"
        assert pack.segment_for(samples.nse_equity(), ProductType.MIS) == "equity_intraday"
        assert pack.segment_for(samples.mcx_crude(), ProductType.NRML) == "commodity_futures"
        usdinr = self.fut.model_copy(
            update={"instrument": self.fut.instrument.model_copy(update={"underlying": "USDINR"})}
        )
        assert pack.segment_for(usdinr, ProductType.NRML) == "currency_futures"


class TestMCX:
    spec = samples.mcx_crude()

    def test_trades_in_the_morning_session_and_needs_a_tick(
        self, registry: RulePackRegistry
    ) -> None:
        req = order(self.spec, quantity="100", limit_price="6500", product=ProductType.NRML)
        assert registry.validate(req, self.spec, nse_state(as_of=NOW, prev_close=None)) == []
        no_tick = self.spec.model_copy(update={"tick_table": None})
        result = registry.validate(req, no_tick, nse_state(as_of=NOW, prev_close=None))
        assert codes(result) == {V.NO_TICK_SIZE}  # commodity ticks are per-contract: fail closed

    def test_late_evening_open_in_us_dst_then_closed(self, registry: RulePackRegistry) -> None:
        req = order(self.spec, quantity="100", limit_price="6500", product=ProductType.NRML)
        late = datetime(2026, 10, 1, 18, 20, tzinfo=UTC)  # 23:50 IST, New York on DST
        assert registry.validate(req, self.spec, MarketState(as_of=late)) == []
        assert codes(
            registry.validate(req, self.spec, MarketState(as_of=late.replace(minute=30)))
        ) == {V.SESSION_CLOSED}

    def test_freeze_quantity(self, registry: RulePackRegistry) -> None:
        req = order(self.spec, quantity="5100", limit_price="6500", product=ProductType.NRML)
        assert codes(registry.validate(req, self.spec, MarketState(as_of=NOW))) == {
            V.FREEZE_QUANTITY
        }

    def test_mis_cutoff_uses_mcx_time(self, registry: RulePackRegistry) -> None:
        req = order(self.spec, quantity="100", limit_price="6500", product=ProductType.MIS)
        ok = MarketState(as_of=datetime(2026, 10, 1, 17, 40, tzinfo=UTC))  # 23:10 IST
        assert registry.validate(req, self.spec, ok) == []
        late = MarketState(as_of=datetime(2026, 10, 1, 17, 50, tzinfo=UTC))  # 23:20 IST (> 23:15)
        assert codes(registry.validate(req, self.spec, late)) == {V.MIS_CUTOFF}


class TestUSEquities:
    aapl, ibm = samples.nasdaq_equity(), samples.nyse_equity()
    now_us = datetime(2026, 10, 1, 15, 0, tzinfo=UTC)  # 11:00 EDT

    def state(self, **kw: object) -> MarketState:
        kw.setdefault("as_of", self.now_us)
        return MarketState(**kw)  # type: ignore[arg-type]

    def test_penny_tick_above_a_dollar_and_sub_penny_below(
        self, registry: RulePackRegistry
    ) -> None:
        assert (
            registry.validate(order(self.aapl, limit_price="189.35"), self.aapl, self.state()) == []
        )
        assert codes(
            registry.validate(order(self.aapl, limit_price="189.355"), self.aapl, self.state())
        ) == {V.TICK_SIZE}
        assert (
            registry.validate(order(self.aapl, limit_price="0.5555"), self.aapl, self.state()) == []
        )
        assert codes(
            registry.validate(order(self.aapl, limit_price="0.55555"), self.aapl, self.state())
        ) == {V.TICK_SIZE}
        assert (
            registry.validate(order(self.aapl, limit_price="1.00"), self.aapl, self.state()) == []
        )

    def test_extended_hours_limit_only(self, registry: RulePackRegistry) -> None:
        pre = self.state(as_of=datetime(2026, 10, 1, 8, 0, tzinfo=UTC))  # 04:00 EDT
        assert registry.validate(order(self.aapl, limit_price="189.35"), self.aapl, pre) == []
        market = order(self.aapl, order_type=OrderType.MARKET, limit_price=None)
        assert codes(registry.validate(market, self.aapl, pre)) == {
            V.ORDER_TYPE_NOT_ALLOWED_IN_SESSION
        }
        assert registry.validate(market, self.aapl, self.state()) == []

    def test_closed_overnight_and_weekend(self, registry: RulePackRegistry) -> None:
        req = order(self.aapl, limit_price="189.35")
        for when in (
            datetime(2026, 10, 1, 1, 0, tzinfo=UTC),
            datetime(2026, 10, 3, 15, 0, tzinfo=UTC),
        ):
            assert codes(registry.validate(req, self.aapl, self.state(as_of=when))) == {
                V.SESSION_CLOSED
            }

    def test_fractional_shares(self, registry: RulePackRegistry) -> None:
        assert (
            registry.validate(
                order(self.ibm, quantity="0.5", limit_price="150.25"), self.ibm, self.state()
            )
            == []
        )
        assert codes(
            registry.validate(
                order(self.ibm, quantity="0.00005", limit_price="150.25"), self.ibm, self.state()
            )
        ) == {V.LOT_SIZE}
        assert V.FRACTIONAL_NOT_ALLOWED in codes(
            registry.validate(
                order(self.aapl, quantity="0.5", limit_price="189.35"), self.aapl, self.state()
            )
        )

    def test_ssr_short_sale_must_be_limit_above_bid(self, registry: RulePackRegistry) -> None:
        ssr = self.state(ssr_active=True, best_bid=D("189.30"))
        short_at_bid = order(self.aapl, side=Side.SELL, limit_price="189.30")
        assert codes(registry.validate(short_at_bid, self.aapl, ssr)) == {V.SHORT_SALE_RESTRICTED}
        short_above = order(self.aapl, side=Side.SELL, limit_price="189.31")
        assert registry.validate(short_above, self.aapl, ssr) == []
        market_short = order(
            self.aapl, side=Side.SELL, order_type=OrderType.MARKET, limit_price=None
        )
        assert codes(registry.validate(market_short, self.aapl, ssr)) == {V.SHORT_SALE_RESTRICTED}
        no_bid = self.state(ssr_active=True)
        assert codes(registry.validate(short_above, self.aapl, no_bid)) == {V.MISSING_MARKET_DATA}
        exit_long = order(self.aapl, side=Side.SELL, limit_price="189.30", reduce_only=True)
        assert registry.validate(exit_long, self.aapl, ssr) == []  # selling longs is unaffected
        assert registry.validate(short_at_bid, self.aapl, self.state()) == []  # no SSR in force

    def test_luld_band_from_state(self, registry: RulePackRegistry) -> None:
        state = self.state(price_band=PriceBand(lower=D("180.00"), upper=D("190.00")))
        assert codes(
            registry.validate(order(self.aapl, limit_price="191.00"), self.aapl, state)
        ) == {V.PRICE_BAND}
        assert registry.validate(order(self.aapl, limit_price="185.00"), self.aapl, state) == []

    def test_unshortable_and_halted(self, registry: RulePackRegistry) -> None:
        spec = self.aapl.model_copy(update={"allows_short": False})
        short = order(spec, side=Side.SELL, limit_price="189.35")
        assert codes(registry.validate(short, spec, self.state())) == {V.SHORT_NOT_ALLOWED}
        assert codes(
            registry.validate(
                order(self.aapl, limit_price="189.35"), self.aapl, self.state(halted=True)
            )
        ) == {V.HALTED}

    def test_time_in_force_does_not_break_validation(self, registry: RulePackRegistry) -> None:
        req = order(self.aapl, limit_price="189.35").model_copy(
            update={"time_in_force": TimeInForce.GTC}
        )
        assert registry.validate(req, self.aapl, self.state()) == []


class TestNegativeAndZeroPricesBug23:
    # WTI crude futures traded at -$37.63 in April 2020; only instruments that flag it may do so.
    es = samples.cme_es()
    now_cme = datetime(2026, 10, 5, 15, 0, tzinfo=UTC)

    def test_zero_is_always_rejected(self, registry: RulePackRegistry) -> None:
        req = order(self.es, limit_price="0")
        assert codes(registry.validate(req, self.es, MarketState(as_of=self.now_cme))) == {
            V.NON_POSITIVE_PRICE
        }
        flagged = self.es.model_copy(update={"allows_negative_price": True})
        assert codes(registry.validate(req, flagged, MarketState(as_of=self.now_cme))) == {
            V.NON_POSITIVE_PRICE
        }

    def test_negative_only_when_the_instrument_allows_it(self, registry: RulePackRegistry) -> None:
        req = order(self.es, limit_price="-37.50")
        assert codes(registry.validate(req, self.es, MarketState(as_of=self.now_cme))) == {
            V.NEGATIVE_PRICE_NOT_ALLOWED
        }
        flagged = self.es.model_copy(update={"allows_negative_price": True})
        assert registry.validate(req, flagged, MarketState(as_of=self.now_cme)) == []
        bad_tick = order(self.es, limit_price="-37.60")
        assert codes(registry.validate(bad_tick, flagged, MarketState(as_of=self.now_cme))) == {
            V.TICK_SIZE
        }

    def test_cme_tick(self, registry: RulePackRegistry) -> None:
        state = MarketState(as_of=self.now_cme)
        assert registry.validate(order(self.es, limit_price="5000.25"), self.es, state) == []
        assert codes(registry.validate(order(self.es, limit_price="5000.10"), self.es, state)) == {
            V.TICK_SIZE
        }


class TestFailClosed:
    def test_unknown_exchange(self, registry: RulePackRegistry) -> None:
        spec = InstrumentSpec(
            instrument=samples.nse_equity().instrument.model_copy(update={"exchange": "XTAI"})
        )
        req = order(spec, limit_price="100")
        assert codes(registry.validate(req, spec, MarketState(as_of=NOW))) == {V.UNKNOWN_EXCHANGE}

    def test_no_tick_table_anywhere(self, registry: RulePackRegistry) -> None:
        spec = samples.nasdaq_equity().model_copy(
            update={
                "instrument": samples.nasdaq_equity().instrument.model_copy(
                    update={
                        "symbol": "X",
                        "asset_class": samples.nasdaq_equity().instrument.asset_class,
                    }
                )
            }
        )
        london = spec.model_copy(
            update={
                "instrument": spec.instrument.model_copy(
                    update={"exchange": "XLON", "currency": "GBP"}
                )
            }
        )
        req = order(london, limit_price="72.5")
        state = MarketState(as_of=datetime(2026, 10, 1, 10, 0, tzinfo=UTC))
        assert codes(registry.validate(req, london, state)) == {V.NO_TICK_SIZE}

    def test_naive_state_timestamp_rejected(self) -> None:
        with pytest.raises(ValueError):
            MarketState(as_of=datetime(2026, 10, 1, 10, 0))  # noqa: DTZ001

    def test_every_pack_loads_and_has_a_schedule_for_each_exchange(
        self, registry: RulePackRegistry
    ) -> None:
        assert {"india", "us", "uk", "eu", "jp", "hk", "au", "ca", "sg", "crypto", "forex"} <= set(
            registry.packs
        )
        for pack in registry.packs.values():
            assert pack.data.reference_baseline in (True, False)
            for exchange in pack.exchanges:
                assert pack.exchange_rules(exchange).schedules, exchange


class TestFees:
    def pack(self, registry: RulePackRegistry, exchange: str) -> DataDrivenRulePack:
        pack = registry.pack_for_exchange(exchange)
        assert isinstance(pack, DataDrivenRulePack)
        return pack

    def test_india_delivery_buy_and_sell_contract_note(self, registry: RulePackRegistry) -> None:
        pack, spec = self.pack(registry, "XNSE"), samples.nse_equity()
        on = date(2026, 10, 1)
        buy = pack.estimate_fees(spec, Side.BUY, D(100), D(2500), on, product=ProductType.CNC)
        # turnover 250,000: STT 0.1% = 250; NSE txn 0.00307% = 7.68; SEBI 0.0001% = 0.25;
        # stamp 0.015% = 37.50; GST 18% x (7.68 + 0.25) = 1.43
        assert {line.id: str(line.amount.amount) for line in buy.lines if line.amount.amount} == {
            "stt_equity_delivery": "250", "txn_xnse_equity": "7.68", "sebi": "0.25",
            "stamp_equity_delivery": "37.50", "gst": "1.43",
        }  # fmt: skip
        assert buy.total.amount == D("296.86") and buy.total.currency == "INR"
        sell = pack.estimate_fees(spec, Side.SELL, D(100), D(2500), on, product=ProductType.CNC)
        assert (
            sell.amount("dp_charges").amount == D("15.34")
            and sell.amount("stamp_equity_delivery").is_zero()
        )
        assert sell.total.amount == D("274.70")

    def test_stt_revision_on_1_april_2026_is_a_dated_data_change(
        self, registry: RulePackRegistry
    ) -> None:
        pack, fut = self.pack(registry, "XNSE"), samples.nifty_future()
        args = (fut, Side.SELL, D(75), D(25000))
        before = pack.estimate_fees(*args, date(2026, 3, 31), product=ProductType.NRML)
        after = pack.estimate_fees(*args, date(2026, 4, 1), product=ProductType.NRML)
        assert before.amount("stt_equity_futures").amount == D("375")  # 0.02% of 1,875,000
        assert after.amount("stt_equity_futures").amount == D("938")  # 0.05%, half-up of 937.5
        assert after.version_effective_from == date(2026, 4, 1) and "STT" in after.source

    def test_options_charge_premium_turnover(self, registry: RulePackRegistry) -> None:
        pack, opt = self.pack(registry, "XNSE"), samples.nifty_option()
        sell = pack.estimate_fees(
            opt, Side.SELL, D(75), D(100), date(2026, 10, 1), product=ProductType.NRML
        )
        assert sell.amount("stt_equity_options").amount == D("11")  # 0.15% of 7,500 = 11.25
        assert sell.amount("txn_xnse_options").amount == D("2.66")

    def test_brokerage_profile_with_cap(self, registry: RulePackRegistry) -> None:
        pack, spec = self.pack(registry, "XNSE"), samples.nse_equity()
        intraday = pack.estimate_fees(spec, Side.BUY, D(100), D(2500), date(2026, 10, 1),
                                      product=ProductType.MIS, brokerage_profile="discount_flat20")  # fmt: skip
        assert intraday.amount("brokerage").amount == D("20.00")  # 0.03% of 250,000 = 75 -> capped
        with pytest.raises(KeyError):
            pack.estimate_fees(
                spec, Side.BUY, D(1), D(1), date(2026, 10, 1), brokerage_profile="nope"
            )

    def test_no_rules_for_a_date_is_an_error_not_a_guess(self, registry: RulePackRegistry) -> None:
        pack, spec = self.pack(registry, "XNSE"), samples.nse_equity()
        with pytest.raises(FeeRulesMissingError, match="update the fee data file"):
            pack.estimate_fees(spec, Side.BUY, D(1), D(1), date(2020, 1, 1))

    def test_us_regulatory_fees_follow_their_effective_dates(
        self, registry: RulePackRegistry
    ) -> None:
        pack, spec = self.pack(registry, "XNAS"), samples.nasdaq_equity()
        args = (spec, Side.SELL, D(100), D(200))
        summer = pack.estimate_fees(*args, date(2026, 6, 1))
        assert summer.amount("sec_fee").amount == D("0.41") and summer.amount(
            "finra_taf"
        ).amount == D("0.02")
        paused = pack.estimate_fees(
            *args, date(2026, 10, 1)
        )  # FINRA TAF paused 1 Oct - 31 Dec 2026
        assert paused.amount("sec_fee").amount == D("0.41") and paused.amount("finra_taf").is_zero()
        assert pack.estimate_fees(spec, Side.BUY, D(100), D(200), date(2026, 6, 1)).total.is_zero()
        year_after = pack.estimate_fees(*args, date(2027, 2, 1))  # the TAF resumes
        assert year_after.amount("sec_fee").amount == D("0.41")
        assert year_after.amount("finra_taf").amount == D("0.02")
        for gap in (date(2028, 1, 3), date(2026, 1, 1)):
            with pytest.raises(FeeRulesMissingError):
                pack.estimate_fees(*args, gap)

    def test_taf_is_capped(self, registry: RulePackRegistry) -> None:
        pack, spec = self.pack(registry, "XNAS"), samples.nasdaq_equity()
        big = pack.estimate_fees(spec, Side.SELL, D(1_000_000), D(10), date(2026, 6, 1))
        assert big.amount("finra_taf").amount == D("9.79")

    def test_uk_stamp_duty_and_hk_stamp_duty(self, registry: RulePackRegistry) -> None:
        lse = samples.nasdaq_equity().model_copy(
            update={
                "instrument": samples.nasdaq_equity().instrument.model_copy(
                    update={"exchange": "XLON", "currency": "GBP"}
                ),
                "price_divisor": D(100),
            }
        )
        uk = self.pack(registry, "XLON").estimate_fees(
            lse, Side.BUY, D(1000), D(250), date(2026, 10, 1)
        )
        assert uk.amount("sdrt").amount == D("12.50")  # 0.5% of GBP 2,500 (250p x 1000)
        hk_spec = lse.model_copy(
            update={
                "instrument": lse.instrument.model_copy(
                    update={"exchange": "XHKG", "currency": "HKD"}
                ),
                "price_divisor": D(1),
            }
        )
        hk = self.pack(registry, "XHKG").estimate_fees(
            hk_spec, Side.SELL, D(1000), D(100), date(2026, 10, 1)
        )
        assert hk.amount("stamp_duty").amount == D("100")

    def test_packs_without_fee_data_say_so(self, registry: RulePackRegistry) -> None:
        # Task 7 gave every equity pack a fee file; crypto and forex venues have none (their fees
        # are the broker's), and asking for one there still says so.
        pack = self.pack(registry, "CRYPTO")
        spec = InstrumentSpec(
            instrument=Instrument(
                symbol="BTC-USDT", exchange="CRYPTO", asset_class=AssetClass.CRYPTO, currency="USDT"
            ),
            lot_size=D("0.0001"),
            allows_fractional=True,
        )
        with pytest.raises(LookupError, match="no fee data"):
            pack.estimate_fees(spec, Side.BUY, D(1), D(1), date(2026, 10, 1))


def _equity(exchange: str, currency: str, symbol: str = "X") -> InstrumentSpec:
    return InstrumentSpec(
        instrument=Instrument(
            symbol=symbol, exchange=exchange, asset_class=AssetClass.EQUITY, currency=currency
        ),
        lot_size=D(1),
        allows_short=True,
    )


class TestInternationalPacks:
    """Gap G-15: the non-India/US packs carry verified ticks, limits, short-sale tests and fees."""

    def pack(self, registry: RulePackRegistry, exchange: str) -> DataDrivenRulePack:
        pack = registry.pack_for_exchange(exchange)
        assert isinstance(pack, DataDrivenRulePack)
        return pack

    def test_tokyo_ticks_daily_limit_and_short_sale_price_test(
        self, registry: RulePackRegistry
    ) -> None:
        pack, spec = self.pack(registry, "XTKS"), _equity("XTKS", "JPY")
        table = pack.tick_table(spec)
        assert table is not None
        assert table.tick_for(D(2999)) == 1 and table.tick_for(D(4000)) == 5
        assert table.tick_for(D(12000)) == 10 and table.tick_for(D(40000)) == 50
        now = datetime(2026, 10, 1, 2, 0, tzinfo=UTC)  # 11:00 Tokyo
        state = MarketState(as_of=now, prev_close=D(2500), last_price=D(2400), best_bid=D(2399))
        band = pack.price_band(spec, state)
        assert band is not None and (band.lower, band.upper) == (D(2000), D(3000))  # 2,500 +/- 500
        assert not pack.short_sale_test_active(spec, state)
        fallen = MarketState(as_of=now, prev_close=D(2500), last_price=D(2240), best_bid=D(2239))
        assert pack.short_sale_test_active(spec, fallen)  # 10.4 % below the close
        short = OrderRequest(
            client_order_id=new_client_order_id(Mode.LIVE), mode=Mode.LIVE, instrument=spec.instrument,
            side=Side.SELL, order_type=OrderType.LIMIT, quantity=D(100), limit_price=D(2240),
            time_in_force=TimeInForce.DAY, strategy_id="s", strategy_version="1",
            created_at=now,
        )  # fmt: skip
        codes = {v.code for v in pack.validate(short, spec, fallen)}
        assert ViolationCode.SHORT_SALE_RESTRICTED in codes  # at the last price: not above it
        ok = short.model_copy(update={"limit_price": D(2245)})
        assert ViolationCode.SHORT_SALE_RESTRICTED not in {
            v.code for v in pack.validate(ok, spec, fallen)
        }

    def test_hong_kong_spread_table_after_the_2026_reduction(
        self, registry: RulePackRegistry
    ) -> None:
        table = self.pack(registry, "XHKG").tick_table(_equity("XHKG", "HKD"))
        assert table is not None
        assert table.tick_for(D("5")) == D("0.005")  # phase 2, 3 Aug 2026
        assert table.tick_for(D("15")) == D("0.01")  # phase 1, 4 Aug 2025
        assert table.tick_for(D("30")) == D("0.02")  # phase 2
        assert table.tick_for(D("75")) == D("0.05")

    def test_the_us_short_sale_restriction_triggers_on_a_ten_percent_fall(
        self, registry: RulePackRegistry
    ) -> None:
        pack, spec = self.pack(registry, "XNAS"), _equity("XNAS", "USD")
        now = datetime(2026, 10, 1, 15, 0, tzinfo=UTC)
        assert pack.short_sale_test_active(
            spec, MarketState(as_of=now, prev_close=D(100), last_price=D("89.9"))
        )
        assert not pack.short_sale_test_active(
            spec, MarketState(as_of=now, prev_close=D(100), last_price=D(91))
        )

    def test_fees_for_the_new_fee_files(self, registry: RulePackRegistry) -> None:
        day = date(2026, 10, 1)
        paris = self.pack(registry, "XPAR").estimate_fees(
            _equity("XPAR", "EUR"), Side.BUY, D(100), D(10), day
        )
        assert paris.total.amount == D("4.00")  # 0.4 % French FTT on a 1,000 purchase
        assert (
            self.pack(registry, "XPAR")
            .estimate_fees(_equity("XPAR", "EUR"), Side.SELL, D(100), D(10), day)
            .total.amount
            == 0
        )  # sales are not taxed
        sg = self.pack(registry, "XSES").estimate_fees(
            _equity("XSES", "SGD"), Side.BUY, D(1000), D(10), day
        )
        assert sg.total.amount == D("4.36")  # (0.0325 % + 0.0075 %) of 10,000 = 4.00, plus 9 % GST
        cn = self.pack(registry, "XSHG").estimate_fees(
            _equity("XSHG", "CNY"), Side.SELL, D(100), D(100), day
        )
        assert cn.total.amount == D("5.64")  # 10,000 x (0.00341 + 0.002 + 0.001 + 0.05) %
        for exchange, ccy in (("XTKS", "JPY"), ("XASX", "AUD"), ("XTSE", "CAD"), ("XETR", "EUR")):
            fees = self.pack(registry, exchange).estimate_fees(
                _equity(exchange, ccy), Side.BUY, D(100), D(10), day
            )
            assert fees.total.amount == 0  # no exchange-level tax there


class TestCME:
    """CME Globex futures (E-mini S&P): per-contract tick from the instrument master, whole contracts,
    Sunday-evening open, the daily 16:00-17:00 CT maintenance break and the weekend."""

    es = samples.cme_es()

    def state(self, when: datetime) -> MarketState:
        return MarketState(as_of=when)

    def test_quarter_point_ticks(self, registry: RulePackRegistry) -> None:
        open_now = datetime(2026, 10, 1, 15, 0, tzinfo=UTC)  # Thursday 10:00 CT
        ok = order(self.es, limit_price="5000.25", product=ProductType.MARGIN)
        off = order(self.es, limit_price="5000.10", product=ProductType.MARGIN)
        assert registry.validate(ok, self.es, self.state(open_now)) == []
        assert codes(registry.validate(off, self.es, self.state(open_now))) == {V.TICK_SIZE}

    def test_whole_contracts_only(self, registry: RulePackRegistry) -> None:
        open_now = datetime(2026, 10, 1, 15, 0, tzinfo=UTC)
        half = order(self.es, quantity="1.5", limit_price="5000.25", product=ProductType.MARGIN)
        assert codes(registry.validate(half, self.es, self.state(open_now))) & {
            V.LOT_SIZE,
            V.FRACTIONAL_NOT_ALLOWED,
        }

    def test_sunday_evening_open_daily_break_and_weekend(self, registry: RulePackRegistry) -> None:
        req = order(self.es, limit_price="5000.25", product=ProductType.MARGIN)
        sunday_open = datetime(2026, 10, 4, 22, 0, tzinfo=UTC)  # Sunday 17:00 CDT
        before_open = datetime(2026, 10, 4, 21, 59, tzinfo=UTC)
        maintenance = datetime(2026, 10, 1, 21, 30, tzinfo=UTC)  # Thursday 16:30 CDT
        saturday = datetime(2026, 10, 3, 15, 0, tzinfo=UTC)
        assert registry.validate(req, self.es, self.state(sunday_open)) == []
        for closed in (before_open, maintenance, saturday):
            assert codes(registry.validate(req, self.es, self.state(closed))) == {V.SESSION_CLOSED}

    def test_a_contract_without_a_tick_table_fails_closed(self, registry: RulePackRegistry) -> None:
        bare = self.es.model_copy(update={"tick_table": None})
        req = order(bare, limit_price="5000.25", product=ProductType.MARGIN)
        assert V.NO_TICK_SIZE in codes(
            registry.validate(req, bare, self.state(datetime(2026, 10, 1, 15, 0, tzinfo=UTC)))
        )
