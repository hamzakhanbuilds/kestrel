"""Adversarial suite (TASK 2 release blockers): every one of these must be rejected - 100 %."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest
from pydantic import ValidationError

from bot.core.enums import AssetClass, Mode, OptionType, OrderType, ProductType, Side
from bot.core.instruments import Instrument, InstrumentSpec, PriceBand
from bot.core.money import Money
from bot.core.orders import Signal
from bot.core.ticks import TickTable
from bot.data.fx import FXRate
from bot.markets import CircuitLock, MarketState
from bot.risk.ceilings import SellerCeilings
from bot.risk.decision import Decision
from bot.risk.ledger import PendingSettlement, SettlementLedger
from bot.risk.limits import profile_limits
from bot.risk.signing import write_signed_limits
from tests.risk.harness import NOW, Harness, aapl, nse_equity, quote_for, replace


def rejected(decision: Decision, by: str | None = None) -> None:
    assert not decision.approved, "must be rejected"
    assert decision.approved_orders == () and decision.approved_order is None
    if by is not None:
        assert decision.rejected_by == by, (
            f"expected {by}, got {decision.rejected_by}: {decision.reason}"
        )


class TestOrderShape:
    def test_oversize_order(self, h: Harness) -> None:
        # A 5-cent stop sizes to 10,000 shares = 18.9x the per-instrument limit.
        rejected(h.evaluate(h.signal(stop_price=D("189.30"))), "exposure")

    def test_wrong_tick(self, h: Harness) -> None:
        d = h.evaluate(h.signal(entry_price=D("189.355")))
        rejected(d, "market_rules")
        assert "TICK_SIZE" in (d.check("market_rules").details["codes"])  # type: ignore[union-attr]

    def test_stop_not_on_tick(self, h: Harness) -> None:
        rejected(h.evaluate(h.signal(stop_price=D("180.355"))), "stop")

    def test_outside_price_band(self, h: Harness) -> None:
        ctx = h.ctx(market=MarketState(as_of=NOW, price_band=PriceBand(lower=D(180), upper=D(185))))
        rejected(h.evaluate(ctx=ctx), "market_rules")

    def test_missing_stop(self, h: Harness) -> None:
        with pytest.raises(ValidationError):
            Signal(
                instrument=aapl().instrument,
                side=Side.BUY,
                strategy_id="s",
                strategy_version="1",
                reason="x",
                created_at=NOW,
            )  # type: ignore[call-arg]
        smuggled = Signal.model_construct(**{**h.signal().model_dump(), "stop_price": None})
        rejected(h.evaluate(smuggled), "inputs")

    @pytest.mark.parametrize("stop", ["190", "189.35"])
    def test_stop_on_wrong_side_or_zero_distance(self, h: Harness, stop: str) -> None:
        market = h.signal(entry_type=OrderType.MARKET, entry_price=None, stop_price=D(stop))
        rejected(h.evaluate(market), "stop")
        smuggled = Signal.model_construct(**{**h.signal().model_dump(), "stop_price": D(stop)})
        rejected(h.evaluate(smuggled), "inputs")

    def test_stop_too_close_or_too_far(self, h: Harness) -> None:
        rejected(h.evaluate(h.signal(stop_price=D("189.34"))), "stop")  # 1 tick < 2 ticks
        rejected(h.evaluate(h.signal(stop_price=D("170"))), "stop")  # > 5 x ATR(3)

    def test_zero_price(self, h: Harness) -> None:
        rejected(h.evaluate(h.signal(entry_price=D(0), stop_price=D(-1))), "market_rules")

    def test_negative_price_where_not_allowed(self, h: Harness) -> None:
        rejected(h.evaluate(h.signal(entry_price=D(-5), stop_price=D(-10))), "market_rules")
        rejected(
            h.evaluate(h.signal(entry_type=OrderType.MARKET, entry_price=None, stop_price=D(-1))),
            "stop",
        )

    def test_negative_price_is_accepted_where_the_instrument_supports_it(self, h: Harness) -> None:
        """Bug #23: WTI-style futures can trade below zero; only flagged instruments may."""
        spec = InstrumentSpec(
            instrument=Instrument(
                symbol="CLZ6",
                exchange="XCME",
                asset_class=AssetClass.FUTURE,
                currency="USD",
                underlying="CL",
                expiry=date(2026, 11, 20),
            ),
            multiplier=D(10),
            tick_table=TickTable.flat("0.01"),
            allows_negative_price=True,
            allows_short=True,
        )
        quote = quote_for(spec, last="-10.00")
        ctx = h.ctx(
            spec,
            quote=quote,
            freshness=h.guard.evaluate(quote, NOW),
            product=ProductType.MARGIN,
            atr=D(1),
            margin_estimator=lambda req: Money.of(1000, "USD"),
        )
        sig = h.signal(spec, entry_price=D("-10.00"), stop_price=D("-12.00"), target_price=D(-5))
        d = h.evaluate(sig, ctx)
        assert d.approved, d.reason
        assert d.approved_order.request.quantity == D(25)  # type: ignore[union-attr]
        flagless = spec.model_copy(update={"allows_negative_price": False})
        rejected(
            h.evaluate(
                h.signal(
                    flagless, entry_price=D("-10.00"), stop_price=D("-12.00"), target_price=D(-5)
                ),
                replace(ctx, spec=flagless),
            ),
            "market_rules",
        )


class TestNonFinite:
    @pytest.mark.parametrize("field", ["atr", "adv", "volatility_percentile", "allocator_weight"])
    @pytest.mark.parametrize("value", [D("NaN"), D("Infinity"), D("-Infinity"), D("sNaN")])
    def test_non_finite_context_numbers(self, h: Harness, field: str, value: D) -> None:
        rejected(h.evaluate(ctx=replace(h.ctx(), **{field: value})), "inputs")

    @pytest.mark.parametrize("field", ["atr", "adv", "quote", "freshness", "events", "clock_check"])
    def test_missing_inputs(self, h: Harness, field: str) -> None:
        d = h.evaluate(ctx=replace(h.ctx(), **{field: None}))
        rejected(d)
        assert d.fault

    @pytest.mark.parametrize("field", ["entry_price", "stop_price", "target_price", "confidence"])
    def test_non_finite_signal_fields(self, h: Harness, field: str) -> None:
        with pytest.raises(ValidationError):
            h.signal(**{field: D("NaN")})
        smuggled = Signal.model_construct(**{**h.signal().model_dump(), field: D("NaN")})
        rejected(h.evaluate(smuggled), "inputs")

    def test_non_finite_inside_nested_objects(self, h: Harness) -> None:
        account = h.account()
        bad_summary = account.summary.model_construct(
            **{
                **dict(account.summary),
                "equity": Money.model_construct(amount=D("NaN"), currency="USD"),
            }
        )
        rejected(h.evaluate(ctx=h.ctx(accounts=(replace(account, summary=bad_summary),))), "inputs")
        bad_quote = quote_for(aapl()).model_construct(
            **{**dict(quote_for(aapl())), "last": D("Infinity")}
        )
        rejected(h.evaluate(ctx=h.ctx(quote=bad_quote)), "inputs")

    def test_float_never_enters(self, h: Harness) -> None:
        with pytest.raises(ValidationError):
            h.signal(entry_price=189.35)  # type: ignore[arg-type]


class TestMarketState:
    def test_stale_quote(self, h: Harness) -> None:
        stale = quote_for(aapl(), at=NOW - timedelta(seconds=10))
        rejected(h.evaluate(ctx=h.ctx(quote=stale)), "instrument")

    def test_freshness_verdict_for_another_instrument(self, h: Harness) -> None:
        other = quote_for(nse_equity(), last="2500")
        rejected(h.evaluate(ctx=h.ctx(freshness=h.guard.evaluate(other, NOW))), "instrument")

    def test_stale_fx(self, h: Harness) -> None:
        h.fx.set_rate(FXRate("USD", "INR", D("83.25"), NOW - timedelta(minutes=5), "old"))
        inr_account = h.account(equity="8325000", currency="INR")
        d = h.evaluate(ctx=h.ctx(accounts=(inr_account,)))
        rejected(d, "mode_and_state")
        assert "base currency" in d.reason and d.fault

    def test_missing_fx_for_instrument_currency(self, h: Harness) -> None:
        jpy = aapl().model_copy(
            update={"instrument": aapl().instrument.model_copy(update={"currency": "JPY"})}
        )
        q = quote_for(jpy)
        rejected(
            h.evaluate(h.signal(jpy), h.ctx(jpy, quote=q, freshness=h.guard.evaluate(q, NOW))),
            "sizing",
        )

    def test_halted(self, h: Harness) -> None:
        rejected(h.evaluate(ctx=h.ctx(market=MarketState(as_of=NOW, halted=True))), "instrument")

    def test_circuit_locked(self, h: Harness) -> None:
        rejected(
            h.evaluate(ctx=h.ctx(market=MarketState(as_of=NOW, circuit_lock=CircuitLock.UPPER))),
            "instrument",
        )

    @pytest.mark.parametrize(
        "when",
        [
            datetime(2026, 10, 1, 22, 0, tzinfo=UTC),  # after hours (extended session)
            datetime(2026, 10, 1, 12, 0, tzinfo=UTC),  # pre-market
            datetime(2026, 10, 3, 15, 0, tzinfo=UTC),  # Saturday
            datetime(2026, 11, 26, 15, 0, tzinfo=UTC),  # Thanksgiving
            datetime(2026, 10, 1, 13, 32, tzinfo=UTC),  # first 5 minutes after the open
            datetime(2026, 10, 1, 19, 57, tzinfo=UTC),  # last 5 minutes before the close
        ],
    )
    def test_outside_tradeable_session(self, h: Harness, when: datetime) -> None:
        h.at(when)
        rejected(h.evaluate(h.signal(), h.ctx()), "instrument")


class TestLimits:
    def test_exceeding_position_count(self, h: Harness) -> None:
        book = tuple(
            h.position(
                aapl().model_copy(
                    update={"instrument": aapl().instrument.model_copy(update={"symbol": f"S{i}"})}
                ),
                "1",
                "100",
            )
            for i in range(12)
        )
        rejected(h.evaluate(ctx=h.ctx(book=book)), "exposure")

    def test_exceeding_gross_exposure(self, h: Harness) -> None:
        big = tuple(
            h.position(
                aapl().model_copy(
                    update={"instrument": aapl().instrument.model_copy(update={"symbol": f"B{i}"})}
                ),
                "140",
                "1000",
            )
            for i in range(10)
        )  # 10 x 14 % = 140 % gross; +10 % new > 150 %
        d = h.evaluate(ctx=h.ctx(book=big))
        rejected(d, "exposure")
        assert "gross" in d.reason

    def test_pending_orders_count_toward_exposure(self, h: Harness) -> None:
        pending = (h.pending(aapl(), Side.BUY, "50", "189.35"),)  # already 9.5 % working
        d = h.evaluate(ctx=h.ctx(pending=pending))
        rejected(d, "exposure")
        assert "AAPL" in d.reason

    def test_exceeding_leverage(self, h: Harness) -> None:
        """Leverage binds when a customer allows more gross exposure than leverage (with the SPEC
        defaults gross < leverage, so the gross check fires first)."""
        h.rewrite_limits(
            profile_limits("balanced").model_copy(
                update={
                    "max_gross_exposure": D("2.5"),
                    "max_leverage": D(2),
                    "max_per_instrument_pct": D(25),
                    "max_per_cluster_pct": D(50),
                }
            )
        )

        def fut(sym: str) -> InstrumentSpec:
            return InstrumentSpec(
                instrument=Instrument(
                    symbol=sym,
                    exchange="XCME",
                    asset_class=AssetClass.FUTURE,
                    currency="USD",
                    underlying="X",
                    expiry=date(2026, 12, 18),
                ),
                tick_table=TickTable.flat("0.25"),
                allows_short=True,
            )

        book = tuple(
            h.position(fut(f"F{i}"), "20", "1000", product=ProductType.MARGIN) for i in range(10)
        )  # 2.0x
        spec = fut("NEW")
        q = quote_for(spec, last="1000.00")
        ctx = h.ctx(
            spec,
            book=book,
            quote=q,
            freshness=h.guard.evaluate(q, NOW),
            atr=D(20),
            product=ProductType.MARGIN,
            margin_estimator=lambda r: Money.of(1, "USD"),
            correlations=None,
        )
        d = h.evaluate(
            h.signal(spec, entry_price=D("1000.00"), stop_price=D("960.00"), target_price=D(1100)),
            ctx,
        )
        rejected(d, "exposure")
        assert "leverage would be 2.12x" in d.reason

    def test_buying_with_unsettled_cash(self, h: Harness) -> None:
        account = h.account(cash="100000", unsettled="95000")
        d = h.evaluate(ctx=h.ctx(accounts=(account,)))
        rejected(d, "cash_settlement")
        ledger = SettlementLedger(
            Money.of(5000, "USD"), [PendingSettlement(Money.of(95000, "USD"), date(2026, 10, 2))]
        )
        rejected(h.evaluate(ctx=h.ctx(cash_ledger=ledger)), "cash_settlement")
        ledger_settled = SettlementLedger(
            Money.of(5000, "USD"), [PendingSettlement(Money.of(95000, "USD"), date(2026, 10, 1))]
        )
        assert h.evaluate(h.signal(strategy_id="other"), h.ctx(cash_ledger=ledger_settled)).approved

    def test_overnight_cash_short_in_india(self, h: Harness) -> None:
        h.at(datetime(2026, 10, 1, 5, 0, tzinfo=UTC))  # 10:30 IST
        spec = nse_equity()
        q = quote_for(spec, last="2500.00", at=h.clock.now())
        base = h.ctx(
            spec,
            quote=q,
            freshness=h.guard.evaluate(q, h.clock.now()),
            product=ProductType.CNC,
            market=MarketState(as_of=h.clock.now(), prev_close=D(2500)),
            atr=D(40),
        )
        short = h.signal(
            spec,
            side=Side.SELL,
            entry_price=D("2500.00"),
            stop_price=D("2540.00"),
            target_price=D(2400),
        )
        d = h.evaluate(short, base)
        rejected(d, "market_rules")
        assert "SHORT_NOT_ALLOWED" in d.check("market_rules").details["codes"]  # type: ignore[union-attr]

    def test_options_when_the_profile_says_off(self, h: Harness) -> None:
        h.rewrite_limits(profile_limits("conservative"))
        spec = InstrumentSpec(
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
        q = quote_for(spec, last="5.00")
        d = h.evaluate(
            h.signal(spec, entry_price=D("5.00"), stop_price=D("3.00"), target_price=D(9)),
            h.ctx(spec, quote=q, freshness=h.guard.evaluate(q, NOW), atr=D(1), options_opt_in=True),
        )
        rejected(d, "options")


class TestIntegrityAndReplay:
    def test_limits_file_tampered(self, h: Harness) -> None:
        h.limits_path.write_text(h.limits_path.read_text().replace("'0.5'", "'0.9'"))
        d = h.evaluate()
        rejected(d, "mode_and_state")
        assert "signature" in d.reason and d.fault

    def test_signature_missing(self, h: Harness) -> None:
        (h.tmp / "risk_limits.yaml.sig").unlink()
        rejected(h.evaluate(), "mode_and_state")

    def test_limit_above_seller_ceiling(self, h: Harness) -> None:
        # The customer's (validly signed) file asks for 1 % risk; the license allows 0.5 %.
        write_signed_limits(
            profile_limits("aggressive"),
            h.limits_path,
            h.limits_keys,
            SellerCeilings.product_maximums(),
        )
        h.system.limits_source._ceilings = SellerCeilings.product_maximums().model_copy(  # type: ignore[attr-defined]
            update={"risk_per_trade_pct": D("0.5")}
        )
        d = h.evaluate()
        rejected(d, "mode_and_state")
        assert "ceiling" in d.reason

    def test_expired_or_reused_approval_token(self, h: Harness) -> None:
        approved = h.evaluate().approved_order
        assert h.system.verify_approval(approved, NOW).ok
        assert "already used" in h.system.verify_approval(approved, NOW).reason
        approved2 = h.evaluate(h.signal(strategy_id="b")).approved_order
        assert "expired" in h.system.verify_approval(approved2, NOW + timedelta(seconds=31)).reason

    def test_duplicate(self, h: Harness) -> None:
        assert h.evaluate().approved
        rejected(h.evaluate(), "duplicate")
        h.at(NOW + timedelta(seconds=11))
        assert h.evaluate(h.signal(), h.ctx()).approved  # outside the 10 s window

    def test_runaway_loop_1000_orders_per_second(self, h: Harness) -> None:
        approved = 0
        for i in range(1000):
            h.clock.set(NOW + timedelta(milliseconds=i))
            d = h.evaluate(h.signal(strategy_id=f"loop{i}"), h.ctx())
            approved += d.approved
            if not d.approved:
                assert d.rejected_by == "order_rate"
        assert approved == 5  # the per-second cap
        per_minute = 0
        for i in range(120):  # 2 per second for a minute -> the per-minute cap (60) binds
            h.at(NOW + timedelta(seconds=2 + i // 2, milliseconds=(i % 2) * 400))
            per_minute += h.evaluate(h.signal(strategy_id=f"m{i}"), h.ctx()).approved
        assert per_minute <= 60

    def test_jurisdiction_ops_cap_binds(self, h: Harness) -> None:
        h.rewrite_limits(profile_limits("balanced").model_copy(update={"jurisdiction_ops_cap": 2}))
        results = []
        for i in range(10):
            h.clock.set(NOW + timedelta(milliseconds=i))
            results.append(h.evaluate(h.signal(strategy_id=f"j{i}"), h.ctx()).approved)
        assert sum(results) == 2

    def test_currency_mismatch_between_ledger_and_account(self, h: Harness) -> None:
        ledger = SettlementLedger(Money.of(100000, "INR"))
        d = h.evaluate(ctx=h.ctx(cash_ledger=ledger))
        rejected(d, "cash_settlement")
        with pytest.raises(ValueError):
            SettlementLedger(
                Money.of(1, "USD"), [PendingSettlement(Money.of(1, "INR"), date(2026, 1, 1))]
            )

    def test_context_from_another_mode(self, h: Harness) -> None:
        d = h.evaluate(ctx=replace(h.ctx(), mode=Mode.LIVE))
        rejected(d, "mode_and_state")
        assert d.fault


def test_every_adversarial_case_was_rejected() -> None:
    """Meta: the classes above cover the TASK 2 adversarial list (documented in docs/risk.md)."""
    names: set[str] = set()
    for cls in (TestOrderShape, TestNonFinite, TestMarketState, TestLimits, TestIntegrityAndReplay):
        names |= {n for n in dir(cls) if n.startswith("test_")}
    required = {
        "test_oversize_order",
        "test_wrong_tick",
        "test_outside_price_band",
        "test_missing_stop",
        "test_stop_on_wrong_side_or_zero_distance",
        "test_stale_quote",
        "test_stale_fx",
        "test_duplicate",
        "test_runaway_loop_1000_orders_per_second",
        "test_zero_price",
        "test_negative_price_where_not_allowed",
        "test_negative_price_is_accepted_where_the_instrument_supports_it",
        "test_non_finite_context_numbers",
        "test_currency_mismatch_between_ledger_and_account",
        "test_halted",
        "test_circuit_locked",
        "test_outside_tradeable_session",
        "test_exceeding_position_count",
        "test_exceeding_leverage",
        "test_exceeding_gross_exposure",
        "test_buying_with_unsettled_cash",
        "test_overnight_cash_short_in_india",
        "test_options_when_the_profile_says_off",
        "test_limits_file_tampered",
        "test_signature_missing",
        "test_limit_above_seller_ceiling",
        "test_expired_or_reused_approval_token",
    }
    assert required <= names, required - names
