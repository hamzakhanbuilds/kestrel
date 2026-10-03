"""The strategy runner and the live risk context: signals go through the Risk Engine and the OMS, nothing else."""

from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal as D

import pytest

from bot.core.enums import Mode, ProductType, Side
from bot.core.journal import EventType
from bot.core.money import Money
from bot.learning.allocation import AllocationResult
from bot.learning.loop import AllocationBook
from bot.learning.store import LearningStore
from bot.risk.alerts import AlertLevel
from bot.runtime.runner import StrategyBinding
from tests.oms.rig import ADAPTER
from tests.runtime.conftest import KEY, Live, Script, bar_at


def last_report(live: Live):  # type: ignore[no-untyped-def]
    return live.runner.last_report[KEY]


# ------------------------------------------------------------------------- entries
async def test_a_signal_is_evaluated_by_the_risk_engine_and_submitted_through_the_oms(
    live: Live,
) -> None:
    live.strategy.actions = [live.strategy.buy(live.runner.ctx)]
    report = await live.next_bar()
    assert (
        report.signals == 1 and report.approved == 1 and not report.rejected and not report.errors
    )  # type: ignore[attr-defined]
    assert live.rig.position() > 0  # filled by the paper broker
    assert live.rig.manager.store.protection(ADAPTER, KEY) is not None  # and protected
    decisions = list(live.rig.h.journal.events(event_type=EventType.RISK_DECISION, limit=None))
    assert decisions and any(KEY in json.dumps(e.payload, default=str) for e in decisions)


async def test_a_rejection_is_counted_and_nothing_is_sent(live: Live) -> None:
    live.strategy.actions = [
        live.strategy.buy(live.runner.ctx, stop="100")
    ]  # a stop 47 % away: the Risk Engine refuses
    report = await live.next_bar()
    assert report.approved == 0 and sum(report.rejected.values()) == 1  # type: ignore[attr-defined]
    assert (
        live.rig.position() == 0 and live.rig.broker.calls.count("place_order") == 0
        if hasattr(live.rig.broker, "calls")
        else True
    )


async def test_without_a_quote_the_engine_rejects_and_no_order_exists(live: Live) -> None:
    live.quotes._quotes.clear()  # noqa: SLF001
    live.strategy.actions = [live.strategy.buy(live.runner.ctx)]
    report = await live.next_bar()
    assert report.approved == 0 and report.rejected  # type: ignore[attr-defined]
    assert live.rig.position() == 0 and not live.rig.broker_orders()


async def test_a_paused_strategy_opens_nothing_but_still_runs(live: Live) -> None:
    live.switchboard.pause("script", "owner", live.rig.h.clock.now())
    live.strategy.actions = [live.strategy.buy(live.runner.ctx)]
    report = await live.next_bar()
    assert report.skipped_paused == 1 and report.approved == 0 and live.rig.position() == 0  # type: ignore[attr-defined]
    assert live.strategy.calls == 1


async def test_unreadable_breaker_state_pauses_entries(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(day: object) -> object:
        raise OSError("state unreadable")

    monkeypatch.setattr(live.runner.system, "breaker_state", broken)
    live.strategy.actions = [live.strategy.buy(live.runner.ctx)]
    report = await live.next_bar()
    assert report.skipped_paused == 1 and live.rig.position() == 0  # type: ignore[attr-defined]


async def test_a_license_freeze_blocks_new_entries_with_the_reason(live: Live) -> None:
    live.runner._entry_blocked = lambda: "license expired"  # noqa: SLF001
    live.strategy.actions = [live.strategy.buy(live.runner.ctx)]
    report = await live.next_bar()
    assert list(report.rejected) == ["entries frozen: license expired"] and live.rig.position() == 0  # type: ignore[attr-defined]


async def test_replayed_bars_are_ignored_and_unknown_instruments_reported(live: Live) -> None:
    live.strategy.actions = [live.strategy.buy(live.runner.ctx)]
    first = bar_at(40)
    await live.runner.on_bar(first)
    calls = live.strategy.calls
    again = await live.runner.on_bar(first)  # the same bar again
    assert live.strategy.calls == calls and again.signals == 0
    stray = first.model_copy(
        update={"instrument_key": "XNAS:NOPE", "exchange_ts": first.exchange_ts + timedelta(days=1)}
    )
    report = await live.runner.on_bar(stray)
    assert report.errors and "no instrument spec" in report.errors[0]


async def test_a_broken_strategy_is_contained_and_reported(live: Live) -> None:
    second = Script()
    second.id = "second"
    second.actions = [second.buy(live.runner.ctx)]
    live.runner.bindings.append(StrategyBinding(second, (KEY,), ADAPTER))
    live.strategy.boom = True
    report = await live.next_bar()
    assert any("strategy bug" in e for e in report.errors) and report.approved == 1  # type: ignore[attr-defined]
    assert [a for a in live.rig.h.system.alerts.alerts if a.code == "runtime.strategy_error"]  # type: ignore[attr-defined]


async def test_an_oms_refusal_is_reported_not_raised(live: Live) -> None:
    live.rig.h.system.reconciliation.flag(
        ADAPTER, "test flag"
    )  # the OMS blocks the adapter (and the engine too)
    live.strategy.actions = [live.strategy.buy(live.runner.ctx)]
    report = await live.next_bar()
    assert report.approved == 0 and live.rig.position() == 0  # type: ignore[attr-defined]


# ------------------------------------------------------------------------- exits, stops, gateways
async def test_an_exit_signal_goes_through_the_oms_and_the_exit_gateway(live: Live) -> None:
    live.strategy.actions = [live.strategy.buy(live.runner.ctx)]
    await live.next_bar()
    assert live.rig.position() > 0
    live.strategy.actions = [live.strategy.exit()]
    report = await live.next_bar()
    await live.rig.manager.catch_up_fills(ADAPTER, since=live.rig.h.clock.now().replace(year=2000))
    assert report.exits == 1 and live.rig.position() == 0  # type: ignore[attr-defined]


async def test_a_partial_exit_closes_only_the_requested_quantity(live: Live) -> None:
    from bot.strategies.base import ExitSignal  # noqa: PLC0415

    live.strategy.actions = [live.strategy.buy(live.runner.ctx)]
    await live.next_bar()
    held = live.rig.position()
    live.strategy.actions = [ExitSignal(KEY, "trim", "script", quantity=held / 2)]
    await live.next_bar()
    await live.rig.manager.catch_up_fills(ADAPTER, since=live.rig.h.clock.now().replace(year=2000))
    assert 0 < live.rig.position() < held


async def test_a_trailing_stop_only_tightens(live: Live) -> None:
    live.strategy.actions = [live.strategy.buy(live.runner.ctx)]
    await live.next_bar()
    protection = live.rig.manager.store.protection(ADAPTER, KEY)
    assert protection is not None
    live.strategy.trail = protection.stop_price + D("3")
    report = await live.next_bar()
    assert report.stops_tightened == 1  # type: ignore[attr-defined]
    live.strategy.trail = protection.stop_price  # looser than the new stop
    report = await live.next_bar()
    assert report.stops_tightened == 0  # type: ignore[attr-defined]
    moved = live.rig.manager.store.protection(ADAPTER, KEY)
    assert moved is not None and moved.stop_price == protection.stop_price + D("3")


async def test_the_exit_gateway_approves_reduce_only_orders_and_refuses_the_rest(
    live: Live,
) -> None:
    live.strategy.actions = [live.strategy.buy(live.runner.ctx)]
    await live.next_bar()
    order = await live.rig.manager.exit_position(
        ADAPTER, KEY, reason="gateway test", fraction=D("0.5")
    )
    assert order is not None  # approved by the engine through the runner
    request = order.request
    assert request.reduce_only and await live.runner.approve_exit(request, ADAPTER) is not None
    stray = request.model_copy(
        update={"instrument": request.instrument.model_copy(update={"symbol": "NOPE"})}
    )
    assert await live.runner.approve_exit(stray, ADAPTER) is None  # unknown instrument: no approval


async def test_repricing_creates_a_fresh_decision_and_forgets_unknown_orders(live: Live) -> None:
    passive = live.runner.ctx.spec(KEY)
    live.strategy.actions = [
        live.strategy.make_signal(
            live.runner.ctx, KEY, Side.BUY, D("180.35"), entry=D("185.00"), reason="passive"
        )
    ]
    assert passive is not None
    await live.next_bar()
    assert live.rig.position() == 0  # a resting limit below the market: still working, never filled
    (cid, (signal, adapter)) = next(iter(live.runner._signals.items()))  # noqa: SLF001
    order = live.rig.manager.get_order(cid)
    assert order is not None
    assert (
        await live.runner.reprice(order, adapter) is None
    )  # inside the duplicate-order window the engine refuses a twin
    live.rig.h.clock.advance(
        timedelta(seconds=25)
    )  # the OMS chases after 20 s: past the 10 s window
    live.rig.h.beat(live.rig.h.clock.now())
    live.quote()
    await live.refresh_account()
    replacement = await live.runner.reprice(order.model_copy(), adapter)
    assert (
        replacement is not None and replacement.request.client_order_id != cid
    )  # a new decision, a new order id
    ghost = order.model_copy(
        update={"request": order.request.model_copy(update={"client_order_id": "P-UNKNOWN"})}
    )
    assert await live.runner.reprice(ghost, adapter) is None
    assert signal.strategy_id == "script"


async def test_the_learning_allocation_only_ever_reduces_the_size(live: Live) -> None:
    live.strategy.actions = [live.strategy.buy(live.runner.ctx)]
    await live.next_bar()
    full = live.rig.position()
    await live.rig.manager.exit_position(ADAPTER, KEY, reason="reset")
    await live.rig.manager.catch_up_fills(ADAPTER, since=live.rig.h.clock.now().replace(year=2000))
    assert live.rig.position() == 0
    book = AllocationBook(LearningStore(live.rig.h.journal))
    result = AllocationResult(
        live.rig.h.clock.now().date(), "r", {"script": D("0.5")}, {"script": D("0.5")}
    )
    book.save("XNAS", result)
    live.builder.allocations = book
    live.strategy.actions = [live.strategy.buy(live.runner.ctx)]
    live.rig.h.clock.advance(timedelta(minutes=10))
    live.rig.h.beat(live.rig.h.clock.now())
    live.quote()
    await live.refresh_account()
    report = await live.next_bar()
    assert report.approved == 1, dict(report.rejected)  # type: ignore[attr-defined]
    half = live.rig.position()
    assert D(0) < half < full  # roughly half the risk budget
    assert live.builder._allocation(live.rig.specs[KEY], "script") == D("0.5")  # noqa: SLF001
    assert live.builder._allocation(live.rig.specs[KEY], None) == D(1)  # noqa: SLF001


# ------------------------------------------------------------------------- the context itself
async def test_the_risk_context_is_built_from_live_state_and_leaves_gaps_as_gaps(
    live: Live,
) -> None:
    live.strategy.actions = [live.strategy.buy(live.runner.ctx)]
    await live.next_bar()
    spec = live.rig.specs[KEY]
    ctx = live.builder.risk_context(spec, ADAPTER, product=ProductType.CASH, strategy_id="script")
    assert (
        ctx.mode is Mode.PAPER
        and ctx.adapter == ADAPTER
        and ctx.quote is not None
        and ctx.freshness is not None
    )
    assert (
        ctx.accounts[0].reconciled and ctx.atr is not None and ctx.atr > 0 and ctx.adv is not None
    )
    assert ctx.book[0].stop_price is not None and ctx.book[0].strategy_id == "script"
    assert ctx.margin_estimator is None  # no estimate source: margin products stay refused
    assert (
        ctx.correlations is None and ctx.sector is None
    )  # not configured here: the engine's safe defaults apply
    assert ctx.market.best_bid is not None and ctx.market.prev_close is not None
    live.rig.h.system.reconciliation.flag(ADAPTER, "mismatch")
    assert (
        not live.builder.risk_context(spec, ADAPTER).accounts[0].reconciled
    )  # a flagged adapter is not "reconciled"


async def test_margin_estimates_come_from_the_adapter_or_an_explicit_rate_never_a_guess(
    live: Live,
) -> None:
    spec = live.rig.specs[KEY]
    live.builder.margin_rate = D("0.2")
    ctx = live.builder.risk_context(spec, ADAPTER)
    assert ctx.margin_estimator is not None
    request = live.rig.approve().request
    estimate = ctx.margin_estimator(request)
    assert estimate == Money(
        amount=spec.notional(request.limit_price or D("189.30"), request.quantity).amount
        * D("0.2"),
        currency="USD",
    )
    live.quotes._quotes.clear()  # noqa: SLF001
    no_price = live.builder.risk_context(spec, ADAPTER).margin_estimator
    assert no_price is not None
    with pytest.raises(ValueError, match="no price"):
        no_price(request.model_copy(update={"limit_price": None}))
    live.rig.broker.estimate_margin = lambda req: Money.of("1", "USD")  # type: ignore[attr-defined]
    assert (
        live.builder.risk_context(spec, ADAPTER).margin_estimator is live.rig.broker.estimate_margin
    )  # type: ignore[attr-defined]


async def test_strategy_context_exposes_only_completed_bars_position_stop_and_equity(
    live: Live,
) -> None:
    ctx = live.runner.ctx
    assert (
        ctx.now == live.rig.h.clock.now()
        and len(ctx.bars(KEY)) >= 30
        and len(ctx.bars(KEY, 5)) == 5
    )
    assert ctx.spec(KEY).key == KEY and ctx.position(KEY) == 0 and ctx.open_stop(KEY) is None
    assert ctx.equity().currency == "USD"
    live.strategy.actions = [live.strategy.buy(ctx)]
    await live.next_bar()
    assert ctx.position(KEY) > 0 and ctx.open_stop(KEY) is not None
    from bot.core.decimals import RoundDirection  # noqa: PLC0415

    assert ctx.round_price(KEY, D("189.337"), RoundDirection.DOWN) == D("189.33")


async def test_a_failing_context_build_rejects_instead_of_guessing(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*a: object, **k: object) -> object:
        raise RuntimeError("cannot build")

    monkeypatch.setattr(live.builder, "risk_context", boom)
    live.strategy.actions = [live.strategy.buy(live.runner.ctx)]
    report = await live.next_bar()
    assert report.approved == 0 and "context: RuntimeError" in report.rejected  # type: ignore[attr-defined]
    assert await live.runner.approve_exit(live.rig.approve().request, ADAPTER) is None
    assert [
        a
        for a in live.rig.h.system.alerts.alerts
        if a.level is AlertLevel.CRITICAL and a.code == "runtime.exit_context_error"
    ]  # type: ignore[attr-defined]


async def test_a_marketable_entry_is_pulled_inside_the_price_band_at_a_circuit_limit(
    live: Live,
) -> None:
    """BUG-015: the marketable-limit buffer pushed entries past the circuit band, so the Risk Engine refused them."""
    from bot.core.enums import OrderType, Timeframe  # noqa: PLC0415
    from bot.core.market import Bar, Quote  # noqa: PLC0415
    from tests.risk import harness  # noqa: PLC0415
    from tests.risk.harness import NOW  # noqa: PLC0415

    spec = harness.nse_equity()  # 20 % band, 0.05 tick
    live.builder.quotes.update(
        Quote(
            instrument_key=spec.key,
            bid=D("1199.90"),
            ask=D("1200.00"),
            last=D("1200.00"),
            exchange_ts=NOW,
            receive_ts=NOW,
        )
    )
    live.builder.bars.add(
        Bar(
            instrument_key=spec.key,
            timeframe=Timeframe.D1,
            open=D("1000"),
            high=D("1010"),
            low=D("990"),
            close=D("1000"),
            volume=D(1000),
            exchange_ts=NOW - timedelta(days=1),
            receive_ts=NOW - timedelta(days=1),
        )
    )  # previous close 1000: the band is 800 to 1200
    market = live.strategy.make_signal(
        live.runner.ctx, KEY, Side.BUY, D("180.35"), reason="x"
    ).model_copy(update={"entry_type": OrderType.MARKET, "entry_price": None})
    live.runner.specs[spec.key] = spec
    priced = live.runner._priced(
        market.model_copy(update={"instrument": spec.instrument}), spec, "alpaca"
    )  # noqa: SLF001
    assert priced.entry_type is OrderType.LIMIT
    assert priced.entry_price == D(
        "1200.00"
    )  # 1200 plus the 10 bp buffer would be 1201.20: outside the band
    sell = market.model_copy(
        update={"instrument": spec.instrument, "side": Side.SELL, "stop_price": D("1300")}
    )
    low = live.builder.quotes.get(spec.key)
    live.builder.quotes.update(
        low.model_copy(update={"bid": D("800.00"), "ask": D("800.10"), "last": D("800.00")})
    )
    assert live.runner._priced(sell, spec, "alpaca").entry_price == D("800.00")  # noqa: SLF001


async def test_sectors_and_correlations_reach_the_risk_context(live: Live) -> None:
    """G-12: the running bot supplies sector and correlation data (SPEC §8.3 checks 6 and 13)."""
    from bot.runtime.correlation import BarCorrelations  # noqa: PLC0415

    live.builder.sectors = {KEY: "tech"}
    live.builder.correlations = BarCorrelations(live.bars, lookback=30, min_returns=10)
    live.strategy.actions = [live.strategy.buy(live.runner.ctx)]
    await live.next_bar()
    spec = live.rig.specs[KEY]
    ctx = live.builder.risk_context(spec, ADAPTER, product=ProductType.CASH, strategy_id="script")
    assert ctx.sector == "tech" and ctx.book[0].sector == "tech"
    assert ctx.correlations is not None and ctx.correlations.correlation(KEY, KEY) == 1
    assert live.builder.adv(KEY) == ctx.adv


def _locked_up(live: Live) -> None:
    """The stock trades at the top of a 5 % circuit with no seller left."""
    from bot.core.market import Quote  # noqa: PLC0415
    from tests.risk.harness import aapl  # noqa: PLC0415

    spec = aapl(circuit_pct=D(5))
    live.rig.specs[KEY] = spec
    live.rig.manager.specs[KEY] = spec
    live.runner.specs[KEY] = spec
    prev = live.bars.last(KEY).close  # type: ignore[union-attr]
    upper = (prev * D("1.05")).quantize(D("0.01"), rounding="ROUND_FLOOR")
    now = live.rig.h.clock.now()
    live.quotes.update(
        Quote(instrument_key=KEY, bid=upper, ask=None, last=upper, bid_size=D(5000),
              exchange_ts=now, receive_ts=now)
    )  # fmt: skip


async def test_a_stock_locked_at_its_upper_circuit_is_shown_to_strategies_and_not_chased(
    live: Live,
) -> None:
    """G-04 (SPEC §4.3): strategies are told about a circuit lock and a buy into it is not sent."""
    _locked_up(live)
    spec = live.runner.specs[KEY]
    assert live.builder.market_state(spec, ADAPTER).circuit_lock.value == "upper"
    view = live.runner.ctx.market(KEY)
    assert view.circuit_lock == "upper" and view.blocks(Side.BUY) and not view.blocks(Side.SELL)
    live.strategy.actions = [live.strategy.buy(live.runner.ctx)]
    report = await live.next_bar()
    _locked_up(live)  # (next_bar does not touch quotes; keep the lock explicit)
    assert report.skipped_circuit == 1 and report.approved == 0  # type: ignore[attr-defined]
    assert live.rig.manager.positions() == [] and live.rig.broker_orders() == []


async def test_without_a_lock_the_market_view_is_open(live: Live) -> None:
    view = live.runner.ctx.market(KEY)
    assert view.circuit_lock == "none" and not view.halted and not view.blocks(Side.BUY)


async def test_bands_and_the_short_sale_trigger_use_yesterdays_close_not_the_last_bar(
    live: Live,
) -> None:
    """BUG-037: with intraday bars the latest bar is from today; the previous session's close is
    the reference for price bands and the short-sale trigger."""
    from bot.core.enums import Timeframe  # noqa: PLC0415
    from bot.core.market import Bar  # noqa: PLC0415

    spec = live.runner.specs[KEY]
    yesterday = live.builder.market_state(spec, ADAPTER).prev_close
    now = live.rig.h.clock.now()
    for minutes, close in ((90, "150"), (30, "149")):  # two intraday bars today
        ts = now - timedelta(minutes=minutes)
        c = D(close)
        live.bars.add(
            Bar(instrument_key=KEY, timeframe=Timeframe.M5, open=c, high=c, low=c, close=c,
                volume=D(1000), exchange_ts=ts, receive_ts=ts)
        )  # fmt: skip
    state = live.builder.market_state(spec, ADAPTER)
    assert state.prev_close == yesterday and state.prev_close != D(149)


async def test_a_short_sale_restriction_carries_over_to_the_next_trading_day(live: Live) -> None:
    """Rule 201 (and Japan's rule) last until the end of the next trading day."""
    from bot.core.market import Quote  # noqa: PLC0415

    spec = live.runner.specs[KEY]
    prev = live.builder.market_state(spec, ADAPTER).prev_close
    assert prev is not None
    now = live.rig.h.clock.now()  # Thursday 1 Oct 2026
    fallen = (prev * D("0.88")).quantize(D("0.01"))
    live.quotes.update(
        Quote(instrument_key=KEY, bid=fallen, ask=fallen + D("0.01"), last=fallen,
              exchange_ts=now, receive_ts=now)
    )  # fmt: skip
    pack = live.builder.pack(spec)
    assert pack.short_sale_test_active(spec, live.builder.market_state(spec, ADAPTER))
    live.rig.h.at(now + timedelta(days=1))  # Friday: carried over, whatever the price does
    live.quotes.update(
        Quote(instrument_key=KEY, bid=prev, ask=prev + D("0.01"), last=prev,
              exchange_ts=now + timedelta(days=1), receive_ts=now + timedelta(days=1))
    )  # fmt: skip
    assert live.builder.market_state(spec, ADAPTER).ssr_active
    live.rig.h.at(now + timedelta(days=4))  # Monday: over
    assert not live.builder.market_state(spec, ADAPTER).ssr_active
