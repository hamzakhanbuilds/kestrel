"""Reconciliation, orphans, kill switch and session behaviour (A.6-A.8)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from bot.brokers.base import HealthStatus
from bot.core.enums import AssetClass, Mode, OrderStatus, OrderType, ProductType, Side, TimeInForce
from bot.core.ids import new_client_order_id
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.market import Quote
from bot.core.orders import OrderRequest
from bot.oms import (
    OmsConfig,
    OmsKillSwitch,
    SessionWatcher,
    accept_broker_position,
    reconcile_adapter,
)
from bot.oms.errors import AdapterBlockedError
from bot.risk.switch_state import KillSwitchState
from tests.oms.rig import FAST, FlakyBroker, Rig
from tests.risk.harness import ADAPTER, aapl, nse_equity

S = OrderStatus


# ------------------------------------------------------------------ reconciliation (A.6, bug #10)
async def test_a_clean_book_reconciles_and_clears_the_flag(rig: Rig) -> None:
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    report = await reconcile_adapter(rig.manager, ADAPTER)
    assert report.clean and rig.h.system.reconciliation.reason(ADAPTER) is None


async def test_a_position_mismatch_halts_the_adapter_for_entries(rig: Rig) -> None:
    await rig.start()
    rig.broker._positions[rig.spec.key] = (D(7), D("189"))  # noqa: SLF001  (the broker has something we do not)
    report = await reconcile_adapter(rig.manager, ADAPTER)
    assert not report.clean and report.mismatches[0].kind == "position_quantity"
    assert rig.h.system.reconciliation.reason(ADAPTER) is not None
    assert rig.alerts("oms.reconciliation_mismatch")
    # the Risk Engine refuses new entries on that adapter...
    rig.h.beat(rig.h.clock.now())
    decision = rig.h.engine.evaluate(rig.h.signal(rig.spec), rig.h.ctx(rig.spec))
    assert not decision.approved and "reconciliation" in decision.reason
    # ...and so does the OMS (defence in depth), even with a valid approval obtained earlier
    rig.h.system.reconciliation.clear(ADAPTER)
    approved = rig.approve()
    rig.h.system.reconciliation.flag(ADAPTER, "manual test flag")
    with pytest.raises(AdapterBlockedError, match="reconciliation"):
        await rig.manager.submit(approved, adapter=ADAPTER)


async def test_the_operator_resolves_a_mismatch_by_accepting_the_broker(rig: Rig) -> None:
    await rig.start()
    rig.broker._positions[rig.spec.key] = (D(7), D("189"))  # noqa: SLF001
    await reconcile_adapter(rig.manager, ADAPTER)
    assert rig.h.system.reconciliation.reason(ADAPTER) is not None
    clean = await accept_broker_position(rig.manager, ADAPTER, rig.spec.key)
    assert clean and rig.position() == 7
    assert rig.h.system.reconciliation.reason(ADAPTER) is None
    assert rig.alerts("oms.unprotected")  # accepted, but no stop is known for it: reported loudly


async def test_a_working_order_the_broker_does_not_know_is_reported(rig: Rig) -> None:
    await rig.start()
    rig.set_market("189.00", "189.50")
    approved = rig.approve()
    order = await rig.manager.submit(approved, adapter=ADAPTER)
    assert order.status is S.ACKNOWLEDGED
    rig.broker._orders.clear()  # noqa: SLF001
    rig.broker._by_client.clear()  # noqa: SLF001
    report = await reconcile_adapter(rig.manager, ADAPTER)
    assert any(m.kind == "missing_order" for m in report.mismatches)
    assert rig.h.system.reconciliation.reason(ADAPTER) is not None


async def test_an_orphan_order_is_cancelled_by_default(rig: Rig) -> None:
    await rig.start()
    rig.set_market("189.00", "189.50")
    spec = rig.spec
    stray = OrderRequest(
        client_order_id=new_client_order_id(Mode.PAPER),
        mode=Mode.PAPER,
        instrument=spec.instrument,
        side=Side.BUY,
        order_type=OrderType.LIMIT,
        quantity=D(5),
        limit_price=D("150"),
        strategy_id="manual",
        strategy_version="0",
        created_at=rig.h.clock.now(),
    )
    await rig.broker.place_order(stray)  # placed behind the OMS's back
    report = await reconcile_adapter(rig.manager, ADAPTER)
    assert len(report.cancelled_orphans) == 1 and rig.alerts("oms.orphan_cancelled")
    assert await rig.broker.open_orders() == []


async def test_an_orphan_order_can_be_adopted_instead(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(
        config=OmsConfig(
            orphan_policy="adopt",
            backoff_base=timedelta(milliseconds=1),
            backoff_cap=timedelta(milliseconds=2),
        )
    )
    await rig.start()
    rig.set_market("189.00", "189.50")
    stray = OrderRequest(
        client_order_id=new_client_order_id(Mode.PAPER),
        mode=Mode.PAPER,
        instrument=rig.spec.instrument,
        side=Side.BUY,
        order_type=OrderType.LIMIT,
        quantity=D(5),
        limit_price=D("150"),
        strategy_id="manual",
        strategy_version="0",
        created_at=rig.h.clock.now(),
    )
    await rig.broker.place_order(stray)
    report = await reconcile_adapter(rig.manager, ADAPTER)
    assert len(report.adopted_orders) == 1 and rig.alerts("oms.orphan_adopted")
    adopted = rig.manager.get_order(report.adopted_orders[0])
    assert adopted is not None and adopted.status is S.ACKNOWLEDGED
    assert len(await rig.broker.open_orders()) == 1  # still live at the broker, now tracked here
    again = await reconcile_adapter(rig.manager, ADAPTER)
    assert again.adopted_orders == [] and again.clean  # not adopted twice


async def test_fills_missed_while_disconnected_are_recovered_from_execution_history(
    rig: Rig,
) -> None:
    await rig.start()
    rig.hold_fills = True  # the stream and the immediate catch-up both missed the fill
    approved = rig.approve()
    order = await rig.manager.submit(approved, adapter=ADAPTER)
    assert order.status is S.ACKNOWLEDGED and rig.position() == 0
    rig.hold_fills = False  # the connection is back
    report = await reconcile_adapter(rig.manager, ADAPTER)
    assert report.fills_recovered == 1 and rig.position() == approved.request.quantity
    assert len(rig.live_stops()) == 1 and report.clean


async def test_the_periodic_cycle_runs_everything(rig: Rig) -> None:
    from bot.oms import run_cycle

    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    out = await run_cycle(rig.manager)
    assert out[ADAPTER].clean and out["watchdog"] == [] and out["unknown_resolved"] == 0


async def test_reconciling_an_unreachable_broker_flags_it(rig: Rig) -> None:
    await rig.start()
    await rig.broker.disconnect()
    report = await reconcile_adapter(rig.manager, ADAPTER)
    assert report.mismatches and report.mismatches[0].kind == "unreachable"
    assert rig.h.system.reconciliation.reason(ADAPTER) is not None


async def test_an_unreachable_broker_flag_still_lets_a_protective_exit_through(rig: Rig) -> None:
    """DECISIONS 93: an unreachable broker is flagged (entries stop) but the position's exit is not
    held hostage once the broker answers again; a real difference blocks exits as before."""
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    await rig.broker.disconnect()
    await reconcile_adapter(rig.manager, ADAPTER)
    flags = rig.h.system.reconciliation
    assert flags.reason(ADAPTER) is not None and not flags.blocks_exits(ADAPTER)
    rig.broker.connected = True  # the broker answers again before the next reconciliation
    rig.h.beat(rig.h.clock.now())
    order = await rig.manager.exit_position(ADAPTER, rig.spec.key, reason="stop hit")
    assert order is not None and rig.position() == 0
    with pytest.raises(AssertionError, match="reconciliation"):
        rig.approve()  # the Risk Engine still refuses entries on the flagged adapter


async def test_a_real_position_difference_still_blocks_exits(rig: Rig) -> None:
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    rig.broker._positions.clear()  # noqa: SLF001 - the broker lost the position
    report = await reconcile_adapter(rig.manager, ADAPTER)
    assert report.mismatches[0].kind == "position_quantity"
    assert rig.h.system.reconciliation.blocks_exits(ADAPTER)
    assert await rig.manager.exit_position(ADAPTER, rig.spec.key, reason="stop hit") is None
    assert rig.alerts("oms.exit_refused")


# ------------------------------------------------------------------ kill switch (A.7)
async def test_freeze_cancels_working_orders_but_leaves_protective_stops_alive(rig: Rig) -> None:
    from bot.oms.store import OrderMeta

    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)  # a filled entry with stop + target
    rig.set_market("189.00", "189.50")
    # a second, resting order (placed through the OMS internals: the position cap would refuse a new approval)
    req = OrderRequest(
        client_order_id=new_client_order_id(Mode.PAPER),
        mode=Mode.PAPER,
        instrument=rig.spec.instrument,
        side=Side.BUY,
        order_type=OrderType.LIMIT,
        quantity=D(5),
        limit_price=D("150"),
        time_in_force=TimeInForce.DAY,
        strategy_id="t",
        strategy_version="1",
        created_at=rig.h.clock.now(),
    )
    resting = await rig.manager._send(
        req, ADAPTER, OrderMeta(req.client_order_id, ADAPTER, "entry", rig.spec.key, "t")
    )  # noqa: SLF001
    assert resting.status is S.ACKNOWLEDGED
    controller = rig.h.system.kill_switch(OmsKillSwitch(rig.manager), rig.h.clock)
    report = await controller.freeze("test", "pytest")
    assert report.state is KillSwitchState.FROZEN and report.cancelled[ADAPTER] >= 1
    assert (rig.manager.get_order(resting.client_order_id) or resting).status is S.CANCELLED
    assert len(rig.live_stops()) == 1  # the open position is still protected
    assert rig.position() > 0


async def test_one_broken_cancel_never_stops_the_others_from_being_cancelled(rig: Rig) -> None:
    """BUG-017: a single unexpected exception in one cancel aborted the whole freeze for that adapter."""
    from bot.oms.store import OrderMeta

    await rig.start()
    rig.set_market("189.00", "189.50")
    resting = []
    for price in ("150", "151", "152"):
        req = OrderRequest(
            client_order_id=new_client_order_id(Mode.PAPER), mode=Mode.PAPER, instrument=rig.spec.instrument,
            side=Side.BUY, order_type=OrderType.LIMIT, quantity=D(5), limit_price=D(price),
            time_in_force=TimeInForce.DAY, strategy_id="t", strategy_version="1", created_at=rig.h.clock.now(),
        )  # fmt: skip
        resting.append(
            await rig.manager._send(
                req, ADAPTER, OrderMeta(req.client_order_id, ADAPTER, "entry", rig.spec.key, "t")
            )  # noqa: SLF001
        )
    broken = resting[1].broker_order_id
    original = rig.broker.cancel_order

    async def flaky_cancel(broker_order_id: str) -> None:
        if broker_order_id == broken:
            raise KeyError("orderId")  # an adapter bug: not an AdapterError
        await original(broker_order_id)

    rig.broker.cancel_order = flaky_cancel  # type: ignore[method-assign]
    cancelled = await OmsKillSwitch(rig.manager).cancel_all_orders(ADAPTER)  # must not raise
    assert cancelled == 2  # the two healthy orders were cancelled; the broken one was reported
    assert rig.alerts("oms.freeze_cancel_failed")
    statuses = {r.broker_order_id: r.status.value for r in rig.broker_orders("entry")}
    assert (
        statuses[resting[0].broker_order_id] == "CANCELLED"
        and statuses[resting[2].broker_order_id] == "CANCELLED"
    )


async def test_flatten_closes_every_position_and_removes_the_stops(rig: Rig) -> None:
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    controller = rig.h.system.kill_switch(OmsKillSwitch(rig.manager), rig.h.clock)
    report = await controller.flatten("test", "pytest")
    assert report.complete, (report.pending, report.errors)
    assert rig.position() == 0 and rig.live_stops() == []
    assert report.elapsed_ms < 5000
    # and nothing new is accepted afterwards
    with pytest.raises(
        AssertionError
    ):  # the Risk Engine refuses entries while the kill switch is engaged
        rig.approve()


async def test_kill_switch_finishes_inside_five_seconds_across_six_adapters(
    make_rig: Callable[..., Rig],
) -> None:
    """6 adapters x 3 positions, 0.3 s broker latency per call (the Task 2 budget scenario)."""
    rig = make_rig()
    specs = {}
    for sym in ("AAPL", "MSFT", "NVDA"):
        inst = Instrument(
            symbol=sym, exchange="XNAS", asset_class=AssetClass.EQUITY, currency="USD"
        )
        specs[inst.key] = InstrumentSpec(instrument=inst, lot_size=D(1), allows_short=True)
    rig.specs.update(specs)
    brokers = []
    for i in range(6):
        b = FlakyBroker(name=f"b{i}", clock=rig.h.clock, specs=specs)
        b.connected = True
        b.latency = 0.3
        brokers.append(b)
        rig.h.system.heartbeats.register(
            f"broker:b{i}", max_silence=timedelta(seconds=60), adapter=f"b{i}"
        )
    manager = rig.new_manager(adapters=brokers)
    rig.manager = manager
    now = rig.h.clock.now()
    for b in brokers:
        for key in specs:
            q = Quote(
                instrument_key=key,
                bid=D("99.90"),
                ask=D("100.10"),
                last=D(100),
                exchange_ts=now,
                receive_ts=now,
            )
            b.set_quote(q)
            manager.quotes[key] = q
            manager.store.set_position(b.name, key, D(100), D(99), strategy_id="t", now=now)
            b._positions[key] = (D(100), D(99))  # noqa: SLF001
    rig.h.beat(now)
    manager.ready = True
    controller = rig.h.system.kill_switch(
        OmsKillSwitch(manager), rig.h.clock, budget=timedelta(seconds=5)
    )
    started = time.monotonic()
    report = await controller.flatten("timing", "pytest")
    elapsed = time.monotonic() - started
    assert report.complete, (report.pending, report.errors)
    assert elapsed < 5.0, f"flatten took {elapsed:.2f}s"
    assert all(p.quantity == 0 for p in manager.store.positions())
    assert len(brokers) == 6 and sum(len(b._orders) for b in brokers) >= 18  # noqa: SLF001


async def test_freeze_survives_a_dead_adapter_and_reports_it(rig: Rig) -> None:
    await rig.start()
    rig.set_market("189.00", "189.50")
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    await rig.broker.disconnect()
    controller = rig.h.system.kill_switch(OmsKillSwitch(rig.manager), rig.h.clock)
    report = await controller.freeze("test", "pytest")
    assert report.state in (
        KillSwitchState.FROZEN,
        KillSwitchState.FREEZING,
    )  # trading is blocked either way
    assert rig.h.system.kill_holder.state is not KillSwitchState.ARMED


# ------------------------------------------------------------------ India MIS, expiry, token expiry (A.8)
IST_1510 = datetime(
    2026, 10, 1, 9, 40, tzinfo=UTC
)  # 15:10 IST, ten minutes before the 15:20 square-off
IST_1100 = datetime(2026, 10, 1, 5, 30, tzinfo=UTC)


async def india_rig(
    make_rig: Callable[..., Rig], at: datetime, *, spec: InstrumentSpec | None = None
) -> Rig:
    rig = make_rig(spec=spec or nse_equity())
    rig.h.at(at)
    rig.set_market("2499.00", "2500.00", last="2500.00")
    await rig.start()
    return rig


def seed_position(rig: Rig, product: ProductType, qty: str = "10") -> None:
    rig.manager.store.set_position(
        ADAPTER,
        rig.spec.key,
        D(qty),
        D("2490"),
        strategy_id="t",
        product=product.value,
        now=rig.h.clock.now(),
    )
    rig.broker._positions[rig.spec.key] = (D(qty), D("2490"))  # noqa: SLF001


async def test_mis_positions_are_closed_before_the_brokers_square_off(
    make_rig: Callable[..., Rig],
) -> None:
    rig = await india_rig(make_rig, IST_1510)
    seed_position(rig, ProductType.MIS)
    watcher = SessionWatcher(rig.manager, rig.h.registry)
    report = await watcher.tick()
    assert report.mis_exits == [rig.spec.key] and rig.position() == 0


async def test_mis_positions_are_left_alone_earlier_in_the_day(
    make_rig: Callable[..., Rig],
) -> None:
    rig = await india_rig(make_rig, IST_1100)
    seed_position(rig, ProductType.MIS)
    report = await SessionWatcher(rig.manager, rig.h.registry).tick()
    assert report.mis_exits == [] and rig.position() == 10


async def test_delivery_positions_are_not_squared_off(make_rig: Callable[..., Rig]) -> None:
    rig = await india_rig(make_rig, IST_1510)
    seed_position(rig, ProductType.CNC)
    assert (await SessionWatcher(rig.manager, rig.h.registry).tick()).mis_exits == []


def nifty_future(expiry_in_days: int, underlying: str = "NIFTY") -> InstrumentSpec:
    from datetime import date

    inst = Instrument(
        symbol=f"{underlying}OCTFUT",
        exchange="XNSE",
        asset_class=AssetClass.FUTURE,
        currency="INR",
        underlying=underlying,
        expiry=date(2026, 10, 1) + timedelta(days=expiry_in_days),
    )
    return InstrumentSpec(
        instrument=inst, lot_size=D(25), allows_short=True, tick_table=nse_equity().tick_table
    )


async def test_an_index_future_is_closed_the_day_before_expiry(
    make_rig: Callable[..., Rig],
) -> None:
    rig = await india_rig(make_rig, IST_1100, spec=nifty_future(1))
    seed_position(rig, ProductType.NRML, "25")
    report = await SessionWatcher(rig.manager, rig.h.registry).tick()
    assert report.expiry_exits == [rig.spec.key] and rig.position() == 0


async def test_stock_derivatives_close_earlier_for_physical_settlement(
    make_rig: Callable[..., Rig],
) -> None:
    far = await india_rig(make_rig, IST_1100, spec=nifty_future(2, "RELIANCE"))
    seed_position(far, ProductType.NRML, "25")
    assert (await SessionWatcher(far.manager, far.h.registry).tick()).expiry_exits == [
        far.spec.key
    ]  # 2 days: physical
    index = await india_rig(make_rig, IST_1100, spec=nifty_future(2, "NIFTY"))
    seed_position(index, ProductType.NRML, "25")
    assert (
        await SessionWatcher(index.manager, index.h.registry).tick()
    ).expiry_exits == []  # index: cash settled


async def test_a_session_about_to_expire_blocks_entries_but_keeps_stops_and_exits(rig: Rig) -> None:
    await rig.start()
    first, second = (
        rig.approve(),
        rig.approve(strategy_id="second"),
    )  # both approved against an empty book
    await rig.manager.submit(first, adapter=ADAPTER)
    expires = rig.h.clock.now() + timedelta(minutes=3)

    async def health() -> HealthStatus:
        return HealthStatus(
            ok=True, detail="ok", checked_at=rig.h.clock.now(), session_expires_at=expires
        )

    rig.broker.health = health  # type: ignore[method-assign]
    report = await SessionWatcher(rig.manager, rig.h.registry).tick()
    assert report.entries_blocked == [ADAPTER] and report.token_alerts
    assert rig.alerts("oms.session_expiring") and rig.alerts("oms.session_blocked")
    with pytest.raises(AdapterBlockedError, match="new orders blocked"):
        await rig.manager.submit(second, adapter=ADAPTER)
    assert len(rig.live_stops()) == 1  # the native stop at the broker is untouched
    exited = await rig.manager.exit_position(
        ADAPTER, rig.spec.key, reason="test"
    )  # exits still work
    assert exited is not None and rig.position() == 0
    # a fresh login lifts the block
    expires = rig.h.clock.now() + timedelta(hours=10)
    await SessionWatcher(rig.manager, rig.h.registry).tick()
    assert rig.manager.handle(ADAPTER).entries_blocked is None


async def test_token_alerts_fire_once_per_threshold(rig: Rig) -> None:
    await rig.start()
    expires = rig.h.clock.now() + timedelta(minutes=50)

    async def health() -> HealthStatus:
        return HealthStatus(
            ok=True, detail="ok", checked_at=rig.h.clock.now(), session_expires_at=expires
        )

    rig.broker.health = health  # type: ignore[method-assign]
    watcher = SessionWatcher(rig.manager, rig.h.registry)
    await watcher.tick()
    await watcher.tick()
    assert len(rig.alerts("oms.session_expiring")) == 1  # the 1-hour alert, once


_ = (asyncio, TimeInForce, aapl, FAST)


async def test_a_scheduled_broker_restart_pauses_entries_without_a_false_mismatch(rig: Rig) -> None:
    await rig.start()
    first = rig.approve()
    state = {"restart": True}

    async def health() -> HealthStatus:
        return HealthStatus(
            ok=True,
            detail="restarting",
            checked_at=rig.h.clock.now(),
            restart_window=state["restart"],
        )

    rig.broker.health = health  # type: ignore[method-assign]
    report = await SessionWatcher(rig.manager, rig.h.registry).tick()
    assert report.entries_blocked == [ADAPTER]
    with pytest.raises(AdapterBlockedError, match="restart window"):
        await rig.manager.submit(first, adapter=ADAPTER)
    await rig.broker.disconnect()  # the gateway is down during the restart
    recon = await reconcile_adapter(rig.manager, ADAPTER)
    assert (
        recon.clean and rig.h.system.reconciliation.reason(ADAPTER) is None
    )  # waited out, not flagged
    state["restart"] = False
    await rig.broker.connect()
    await SessionWatcher(rig.manager, rig.h.registry).tick()
    assert (
        rig.manager.handle(ADAPTER).entries_blocked is None
        and not rig.manager.handle(ADAPTER).restart_window
    )
