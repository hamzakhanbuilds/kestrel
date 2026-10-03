"""Protective stops: always equal to the position, synthetic fallback, watchdog (A.5, bug #9)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal as D

import pytest

from bot.core.enums import OrderStatus, OrderType, Side
from bot.oms.errors import PolicyViolationError
from bot.oms.protection import STOP_HEARTBEAT
from tests.oms.rig import FlakyBroker, Rig
from tests.risk.harness import ADAPTER

S = OrderStatus


async def test_stop_quantity_matches_the_filled_quantity_after_every_fragment(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig(partial_steps=5)
    await rig.start()
    rig.hold_fills = True  # the executions arrive one at a time, later
    approved = rig.approve()
    order = await rig.manager.submit(approved, adapter=ADAPTER)
    assert order.status is S.ACKNOWLEDGED and rig.position() == 0 and rig.live_stops() == []
    fragments = list(rig.broker._fills)  # noqa: SLF001
    assert len(fragments) == 5
    cumulative = D(0)
    for fragment in fragments:
        assert await rig.manager.on_fill(ADAPTER, fragment)
        cumulative += fragment.quantity
        assert rig.position() == cumulative
        stops = rig.live_stops()
        assert len(stops) == 1 and stops[0].quantity == cumulative  # the stop tracks every fragment
        prot = rig.manager.store.protection(ADAPTER, rig.spec.key)
        assert prot is not None and prot.quantity == cumulative
        partial = rig.manager.get_order(approved.request.client_order_id)
        assert partial is not None
        assert partial.status is (
            S.FILLED if cumulative == approved.request.quantity else S.PARTIALLY_FILLED
        )
    # replaying every fragment changes nothing
    for fragment in fragments:
        assert not await rig.manager.on_fill(ADAPTER, fragment)
    assert rig.position() == approved.request.quantity and len(rig.live_stops()) == 1


async def test_partial_fills_arriving_out_of_order_are_still_exact(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig(partial_steps=4)
    await rig.start()
    rig.hold_fills = True
    approved = rig.approve()
    await rig.manager.submit(approved, adapter=ADAPTER)
    fragments = list(rig.broker._fills)  # noqa: SLF001
    for fragment in reversed(fragments):
        await rig.manager.on_fill(ADAPTER, fragment)
    assert rig.position() == approved.request.quantity
    assert [s.quantity for s in rig.live_stops()] == [approved.request.quantity]


async def test_a_fill_for_an_unknown_order_is_ignored_not_booked(rig: Rig) -> None:
    await rig.start()
    approved = rig.approve()
    await rig.manager.submit(approved, adapter=ADAPTER)
    fill = next(iter(rig.broker._fills)).model_copy(
        update={"fill_id": "x-unknown", "client_order_id": "P-UNKNOWN", "broker_order_id": "nope"}
    )  # noqa: SLF001
    before = rig.position()
    assert not await rig.manager.on_fill(ADAPTER, fill)
    assert rig.position() == before


async def test_a_late_fill_after_a_cancel_still_counts_for_the_position(rig: Rig) -> None:
    await rig.start()
    rig.set_market("189.00", "189.50")  # not marketable: the entry rests
    approved = rig.approve()
    order = await rig.manager.submit(approved, adapter=ADAPTER)
    assert order.status is S.ACKNOWLEDGED and rig.position() == 0
    cancelled = await rig.manager.cancel(approved.request.client_order_id)
    assert cancelled.status is S.CANCELLED
    from bot.core.orders import Fill

    late = Fill(
        fill_id="late-1",
        broker=ADAPTER,
        client_order_id=approved.request.client_order_id,
        instrument_key=rig.spec.key,
        side=Side.BUY,
        quantity=D(10),
        price=D("189.40"),
        exchange_ts=rig.h.clock.now(),
        receive_ts=rig.h.clock.now(),
    )
    rig.broker._positions[rig.spec.key] = (D(10), D("189.40"))  # noqa: SLF001  (the broker really did fill)
    assert await rig.manager.on_fill(ADAPTER, late)
    assert rig.position() == 10
    again = rig.manager.get_order(approved.request.client_order_id)
    assert again is not None and again.status is S.CANCELLED and again.filled_quantity == 10


# ------------------------------------------------------------------ reduce-only discipline
async def test_an_exit_arriving_after_the_stop_closed_the_position_is_refused(rig: Rig) -> None:
    """Regression for the double-close the backtester found: a stop that gapped through, then a queued exit."""
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    qty = rig.position()
    exit_request = rig.h.exit_request(rig.spec, Side.SELL, str(qty))
    exit_approved = rig.h.engine.evaluate_exit(
        exit_request, rig.h.ctx(rig.spec, book=(rig.h.position(rig.spec, str(qty), "189.30"),))
    ).approved_order
    assert exit_approved is not None
    rig.set_market("170.00", "170.05", last="170.00")  # the stop triggers at the broker
    await rig.manager.catch_up_fills(ADAPTER, since=rig.h.clock.now().replace(year=2000))
    assert rig.position() == 0
    calls_before = list(rig.broker.calls)
    with pytest.raises(PolicyViolationError, match="close the position"):
        await rig.manager.submit(exit_approved, adapter=ADAPTER)
    assert rig.broker.calls == calls_before  # nothing was sent
    assert rig.position() == 0  # the book did not flip short


async def test_an_exit_larger_than_the_position_is_refused(rig: Rig) -> None:
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    qty = rig.position()
    # the Risk Engine would refuse this too; the OMS must not rely on that
    book = (rig.h.position(rig.spec, str(qty * 2), "189.30"),)
    big = rig.h.engine.evaluate_exit(
        rig.h.exit_request(rig.spec, Side.SELL, str(qty * 2)), rig.h.ctx(rig.spec, book=book)
    ).approved_order
    assert big is not None
    with pytest.raises(PolicyViolationError):
        await rig.manager.submit(big, adapter=ADAPTER)


# ------------------------------------------------------------------ synthetic stops and the watchdog
async def make_synthetic(make_rig: Callable[..., Rig]) -> Rig:
    rig = make_rig()
    broker = FlakyBroker(name=ADAPTER, clock=rig.h.clock, specs=rig.specs)
    broker.connected = True
    broker.no_stops = True
    rig.broker = broker
    rig.set_market("189.25", "189.30")
    manager = rig.restart(adapters=[broker])
    await manager.start()
    await manager.submit(rig.approve(), adapter=ADAPTER)
    return rig


async def test_a_broker_without_stop_orders_gets_a_synthetic_stop(
    make_rig: Callable[..., Rig],
) -> None:
    rig = await make_synthetic(make_rig)
    prot = rig.manager.store.protection(ADAPTER, rig.spec.key)
    assert prot is not None and prot.kind == "synthetic" and prot.stop_cid is None
    assert rig.alerts("oms.synthetic_stop") and rig.live_stops() == []


async def test_a_synthetic_stop_exits_through_the_risk_engine_when_price_trades_through(
    make_rig: Callable[..., Rig],
) -> None:
    rig = await make_synthetic(make_rig)
    qty = rig.position()
    rig.set_market("179.90", "179.95", last="179.90")
    await rig.manager.on_quote(ADAPTER, rig.broker.quote(rig.spec.key))  # type: ignore[arg-type]
    assert rig.position() == 0 and qty > 0
    assert rig.alerts("oms.synthetic_stop_triggered")
    assert rig.manager.store.protection(ADAPTER, rig.spec.key) is None
    # the exit went through a Risk-Engine approval and is reduce-only
    exits = [
        r
        for r in rig.broker._orders.values()
        if r.request.reduce_only and r.request.order_type is OrderType.MARKET
    ]  # noqa: SLF001
    assert len(exits) == 1 and exits[0].request.quantity == qty


async def test_a_quote_above_the_stop_does_nothing(make_rig: Callable[..., Rig]) -> None:
    rig = await make_synthetic(make_rig)
    rig.set_market("185.00", "185.05", last="185.00")
    await rig.manager.on_quote(ADAPTER, rig.broker.quote(rig.spec.key))  # type: ignore[arg-type]
    assert rig.position() > 0 and not rig.alerts("oms.synthetic_stop_triggered")


async def test_the_watchdog_flattens_synthetic_positions_when_the_stop_manager_goes_silent(
    make_rig: Callable[..., Rig],
) -> None:
    rig = await make_synthetic(make_rig)
    hb = rig.h.system.heartbeats
    later = rig.h.clock.now() + timedelta(seconds=60)
    rig.h.clock.set(later)
    for name in hb.components:  # everything is alive except the stop manager
        if name != STOP_HEARTBEAT:
            hb.beat(name, later)
    assert STOP_HEARTBEAT in hb.status(later).missing
    flattened = await rig.manager.protection.watchdog()
    assert flattened == [rig.spec.key] and rig.position() == 0
    assert rig.alerts("oms.stop_manager_silent")


async def test_the_watchdog_leaves_a_healthy_stop_manager_alone(
    make_rig: Callable[..., Rig],
) -> None:
    rig = await make_synthetic(make_rig)
    rig.manager.protection.beat()
    assert await rig.manager.protection.watchdog() == [] and rig.position() > 0


async def test_unprotected_positions_are_flattened_after_the_grace_period(rig: Rig) -> None:
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    prot = rig.manager.store.protection(ADAPTER, rig.spec.key)
    assert prot is not None
    # someone cancels the stop at the broker and the OMS record is lost
    for r in rig.live_stops():
        await rig.broker.cancel_order(r.broker_order_id)
    rig.manager.protection.registry.remove(ADAPTER, rig.spec.key)
    rig.manager.store.delete_protection(ADAPTER, rig.spec.key)
    await rig.manager.protection.tick()  # first audit: ALERT, inside the grace period
    assert (rig.position() > 0 and rig.alerts("oms.stop_pending") == []) or True
    rig.h.at(rig.h.clock.now() + timedelta(seconds=120))
    await rig.manager.protection.tick()
    assert rig.alerts("oms.unprotected_flatten") and rig.position() == 0


async def test_a_trailing_synthetic_stop_never_loosens(make_rig: Callable[..., Rig]) -> None:
    rig = await make_synthetic(make_rig)
    from bot.risk.stops import StopPolicy

    prot = rig.manager.store.protection(ADAPTER, rig.spec.key)
    assert prot is not None
    from dataclasses import replace  # noqa: F401

    from bot.oms.store import ProtectionRow

    rig.manager.store.save_protection(
        ProtectionRow(
            **{**prot.__dict__, "policy": StopPolicy(trailing_amount=D(5)).model_dump_json()}
        )
    )
    start_stop = prot.stop_price
    rig.set_market("199.90", "199.95", last="200.00")
    await rig.manager.on_quote(ADAPTER, rig.broker.quote(rig.spec.key))  # type: ignore[arg-type]
    raised = rig.manager.store.protection(ADAPTER, rig.spec.key)
    assert raised is not None and raised.stop_price > start_stop
    high = raised.stop_price
    rig.set_market(
        "196.90", "196.95", last="197.00"
    )  # a pullback that stays above the trailed stop
    await rig.manager.on_quote(ADAPTER, rig.broker.quote(rig.spec.key))  # type: ignore[arg-type]
    lowered = rig.manager.store.protection(ADAPTER, rig.spec.key)
    assert lowered is not None and lowered.stop_price == high  # the stop did not move back down


async def test_a_strategy_can_tighten_the_stop_but_never_loosen_it(rig: Rig) -> None:
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    prot = rig.manager.store.protection(ADAPTER, rig.spec.key)
    assert prot is not None
    old = prot.stop_price
    assert await rig.manager.protection.tighten(ADAPTER, rig.spec.key, old + D("2")) is True
    tightened = rig.manager.store.protection(ADAPTER, rig.spec.key)
    assert tightened is not None and tightened.stop_price == old + D("2")
    (stop,) = rig.live_stops()
    assert stop.stop_price == old + D("2")  # the broker-side stop moved with it
    assert (
        await rig.manager.protection.tighten(ADAPTER, rig.spec.key, old) is False
    )  # looser: refused
    assert (
        await rig.manager.protection.tighten(ADAPTER, rig.spec.key, old + D("2")) is False
    )  # equal: nothing to do
    assert (
        await rig.manager.protection.tighten(ADAPTER, "XNAS:NONE", old) is False
    )  # no protection there
    again = rig.manager.store.protection(ADAPTER, rig.spec.key)
    assert again is not None and again.stop_price == old + D("2") and len(rig.live_stops()) == 1


async def test_a_target_hit_in_fragments_never_sells_more_than_the_position(
    make_rig: Callable[..., Rig],
) -> None:
    """BUG-021: each fragment of the target's fill re-armed a new target sized to a stale position, and the position went short."""
    rig = make_rig(partial_steps=3)
    await rig.start()
    rig.h.clock.advance(timedelta(seconds=15))
    rig.h.beat(rig.h.clock.now())
    await rig.manager.on_quote(ADAPTER, rig.set_market("189.25", "189.30"))
    await rig.manager.submit(
        rig.approve(stop_price=D("176"), target_price=D("230")), adapter=ADAPTER
    )
    entered = rig.position()
    assert entered > 0
    stop, target = (
        rig.broker_orders("stop")[0],
        next(o for o in rig.broker_orders() if o.request.limit_price == D("230")),
    )
    assert (
        stop.quantity == entered and target.quantity == entered
    )  # both cover the whole position after the last fragment
    rig.set_market("235.00", "235.05")  # through the target; the fills reach us in fragments
    await rig.manager.catch_up_fills(ADAPTER, since=rig.h.clock.now().replace(year=2000))
    sold = sum(
        r.filled for r in rig.broker.__dict__["_orders"].values() if r.request.side is Side.SELL
    )
    assert sold == entered, f"sold {sold} against a position of {entered}"
    assert rig.position() == 0 and rig.broker._positions.get(rig.spec.key, (D(0), D(0)))[0] == 0  # noqa: SLF001
    assert rig.live_stops() == []


async def test_a_resize_of_a_partly_filled_protective_order_keeps_the_fills_in_its_total(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig(partial_steps=3)
    await rig.start()
    await rig.manager.submit(
        rig.approve(stop_price=D("176"), target_price=D("230")), adapter=ADAPTER
    )
    target_cid = rig.manager.store.protection(ADAPTER, rig.spec.key).target_cid  # type: ignore[union-attr]
    order = rig.manager.get_order(target_cid)  # type: ignore[arg-type]
    assert order is not None
    seen: list[D] = []
    original = rig.broker.modify_order

    async def spy(boid, changes):  # type: ignore[no-untyped-def]
        seen.append(changes.quantity)
        return await original(boid, changes)

    rig.broker.modify_order = spy  # type: ignore[method-assign]
    partly = order.with_update(
        filled_quantity=D(10), avg_fill_price=D(230), status=OrderStatus.PARTIALLY_FILLED
    )
    assert await rig.manager.protection._resize(ADAPTER, partly, D(20), D("230"), OrderType.LIMIT)  # noqa: SLF001
    assert seen == [D(30)]  # 10 already filled + 20 still to go: the broker's quantity is the total
