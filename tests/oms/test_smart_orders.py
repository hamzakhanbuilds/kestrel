"""Slicing with parent/child tracking, per-instrument serialisation, chase (A.4, bugs #8, #24)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal as D

import pytest

from bot.core.enums import OrderStatus
from tests.oms.rig import Rig
from tests.risk.harness import ADAPTER, aapl

S = OrderStatus


async def sliced_rig(make_rig: Callable[..., Rig], freeze: int = 20, **kw: object) -> Rig:
    rig = make_rig(spec=aapl(freeze_quantity=D(freeze)), **kw)
    await rig.start()
    return rig


async def test_an_order_above_the_freeze_quantity_is_sliced_into_children(
    make_rig: Callable[..., Rig],
) -> None:
    rig = await sliced_rig(make_rig)
    approved = rig.approve()
    assert approved.requires_slicing and approved.freeze_quantity == 20
    parent = await rig.manager.submit(approved, adapter=ADAPTER)
    kids = rig.manager.store.children(approved.request.client_order_id)
    assert [k.request.quantity for k in kids] == [D(20), D(20), D(15)]
    assert all(k.request.parent_client_order_id == approved.request.client_order_id for k in kids)
    assert len({k.client_order_id for k in kids}) == 3  # distinct ids, all in the paper namespace
    assert parent.status is S.FILLED and parent.filled_quantity == approved.request.quantity
    assert rig.position() == approved.request.quantity
    # one protective stop for the *total* position, not one per child
    assert [s.quantity for s in rig.live_stops()] == [approved.request.quantity]
    # nothing larger than the freeze quantity ever reached the broker as an entry
    entries = [r for r in rig.broker_orders() if not r.request.reduce_only]
    assert max(r.request.quantity for r in entries) <= 20


async def test_the_parent_state_is_derived_from_its_children(make_rig: Callable[..., Rig]) -> None:
    rig = await sliced_rig(make_rig)
    rig.set_market("189.00", "189.50")  # nothing is marketable: every child rests
    approved = rig.approve()
    parent = await rig.manager.submit(approved, adapter=ADAPTER)
    assert parent.status is S.ACKNOWLEDGED and parent.filled_quantity == 0
    kids = rig.manager.store.children(approved.request.client_order_id)
    assert all(k.status is S.ACKNOWLEDGED for k in kids)
    cancelled = await rig.manager.cancel(
        approved.request.client_order_id
    )  # a parent cancel cancels its children
    assert cancelled.status is S.CANCELLED
    assert all(
        k.status is S.CANCELLED
        for k in rig.manager.store.children(approved.request.client_order_id)
    )


async def test_a_rejected_slice_stops_the_remaining_slices(make_rig: Callable[..., Rig]) -> None:
    rig = await sliced_rig(make_rig)
    approved = rig.approve()
    rig.broker.reject_next = "no"
    parent = await rig.manager.submit(approved, adapter=ADAPTER)
    kids = rig.manager.store.children(approved.request.client_order_id)
    assert len(kids) == 1 and kids[0].status is S.REJECTED  # slices 2 and 3 were never sent
    assert parent.status is S.REJECTED and rig.alerts("oms.slice_halted")


async def test_partial_children_make_the_parent_partially_filled(
    make_rig: Callable[..., Rig],
) -> None:
    rig = await sliced_rig(make_rig)
    rig.hold_fills = True
    approved = rig.approve()
    await rig.manager.submit(approved, adapter=ADAPTER)
    fills = list(rig.broker._fills)  # noqa: SLF001
    await rig.manager.on_fill(ADAPTER, fills[0])  # only the first child's fill is known
    parent = rig.manager.get_order(approved.request.client_order_id)
    assert (
        parent is not None
        and parent.status is S.PARTIALLY_FILLED
        and parent.filled_quantity == fills[0].quantity
    )
    for f in fills[1:]:
        await rig.manager.on_fill(ADAPTER, f)
    parent = rig.manager.get_order(approved.request.client_order_id)
    assert parent is not None and parent.status is S.FILLED


# ------------------------------------------------------------------ serialisation (bug #24)
async def test_two_strategies_racing_on_one_instrument_are_serialised(rig: Rig) -> None:
    await rig.start()
    a = rig.approve(strategy_id="trend")
    b = rig.approve(strategy_id="orb")
    results = await asyncio.gather(
        rig.manager.submit(a, adapter=ADAPTER), rig.manager.submit(b, adapter=ADAPTER)
    )
    assert all(r.status is S.FILLED for r in results)
    calls = rig.broker.calls
    ia, ib = (
        calls.index(f"place:{a.request.client_order_id}"),
        calls.index(f"place:{b.request.client_order_id}"),
    )
    first, second = sorted((ia, ib))
    # everything A did (entry, stop, target) finished before B's entry reached the broker
    between = [c for c in calls[first + 1 : second] if c.startswith("place:")]
    assert len(between) >= 2  # A's protective orders sit between the two entries
    total = a.request.quantity + b.request.quantity
    assert rig.position() == total
    assert [s.quantity for s in rig.live_stops()] == [total]  # one stop, sized to the net position


async def test_different_instruments_are_not_blocked_by_each_other(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig()
    await rig.start()
    lock_a = rig.manager.locks.lock(ADAPTER, "XNAS:AAPL")
    lock_b = rig.manager.locks.lock(ADAPTER, "XNAS:MSFT")
    assert lock_a is not lock_b and rig.manager.locks.lock(ADAPTER, "XNAS:AAPL") is lock_a


# ------------------------------------------------------------------ chase (limit-first execution)
class Repricer:
    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.calls = 0

    async def reprice(self, order: object, adapter: str) -> object:
        self.calls += 1
        return self.rig.approve(entry_price=D("189.75"))  # a price that now crosses the ask


async def test_a_stale_working_limit_is_repriced_through_a_fresh_approval(rig: Rig) -> None:
    await rig.start()
    rig.set_market("189.60", "189.70")
    first = rig.approve(entry_price=D("189.35"))
    order = await rig.manager.submit(first, adapter=ADAPTER)
    assert order.status is S.ACKNOWLEDGED
    repricer = Repricer(rig)
    manager = rig.restart(repricer=repricer)  # type: ignore[arg-type]
    await manager.start()
    assert await manager.chase_working_orders() == 0  # not stale yet
    rig.h.at(rig.h.clock.now() + timedelta(seconds=30))
    assert await manager.chase_working_orders() == 1
    old = manager.get_order(first.request.client_order_id)
    assert old is not None and old.status is S.CANCELLED
    assert rig.position() > 0 and repricer.calls == 1
    assert await manager.chase_working_orders() == 0  # one chase per stale order


async def test_entries_are_sliced_by_average_daily_volume(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.manager = rig.new_manager(adv=lambda key: D(400))  # 5 % of ADV = 20 shares per slice
    await rig.start()
    approved = rig.approve()
    assert not approved.requires_slicing  # no freeze quantity on this instrument
    parent = await rig.manager.submit(approved, adapter=ADAPTER)
    kids = rig.manager.store.children(approved.request.client_order_id)
    assert [k.request.quantity for k in kids] == [D(20), D(20), D(15)]
    assert parent.filled_quantity == approved.request.quantity


async def test_unknown_adv_or_no_provider_does_not_slice(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig()
    rig.manager = rig.new_manager(adv=lambda key: None)
    await rig.start()
    approved = rig.approve()
    await rig.manager.submit(approved, adapter=ADAPTER)
    assert rig.manager.store.children(approved.request.client_order_id) == []


async def test_too_many_slices_is_refused_before_anything_is_sent(
    make_rig: Callable[..., Rig],
) -> None:
    from bot.oms import OmsConfig
    from bot.oms.errors import PolicyViolationError
    from tests.oms.rig import FAST

    rig = make_rig(config=FAST.model_copy(update={"max_slices": 2}))
    rig.manager = rig.new_manager(adv=lambda key: D(400))
    await rig.start()
    approved = rig.approve()
    with pytest.raises(PolicyViolationError, match="slice"):
        await rig.manager.submit(approved, adapter=ADAPTER)
    assert rig.broker_orders() == []
    assert isinstance(rig.config, OmsConfig)
