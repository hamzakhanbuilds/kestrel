"""Crash injected at every persistence point -> restart -> no duplicates, every position protected
(TASK 3 A.9, bug classes #2, #9, #10, #11)."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from bot.core.enums import OrderStatus
from bot.core.journal.events import EventType
from bot.oms.errors import SimulatedCrash
from bot.oms.faults import CRASH_POINTS
from bot.oms.recovery import run_cycle
from tests.oms.rig import Rig
from tests.risk.harness import ADAPTER


def assert_invariants(rig: Rig, cid: str) -> None:
    broker = rig.broker
    mine = [r for r in broker._orders.values() if r.request.client_order_id == cid]  # noqa: SLF001
    assert len(mine) <= 1, "the entry exists at the broker more than once"
    assert broker.calls.count(f"place:{cid}") <= 1, "the entry was sent more than once"
    held = rig.position()
    assert held == broker._positions.get(rig.spec.key, (0, 0))[0], (
        "our book and the broker disagree"
    )  # noqa: SLF001
    live = rig.live_stops()
    if held != 0:
        assert len(live) == 1, f"{len(live)} stops for a position of {held}"
        assert live[0].quantity == abs(held), "the stop does not match the position"
        prot = rig.manager.store.protection(ADAPTER, rig.spec.key)
        assert prot is not None and prot.quantity == abs(held)
    else:
        assert live == []
    assert rig.manager.wa.unresolved(EventType.ORDER_SUBMIT) == []
    assert rig.h.journal.verify_chain().ok


@pytest.mark.parametrize("point", CRASH_POINTS)
async def test_crash_at_every_persistence_point(make_rig: Callable[..., Rig], point: str) -> None:
    rig = make_rig()
    await rig.start()
    approved = rig.approve()
    rig.faults.arm(point)
    with pytest.raises(SimulatedCrash):
        await rig.manager.submit(approved, adapter=ADAPTER)
    assert point in rig.faults.hits

    manager = rig.restart()  # a new process: new memory, same journal, same (still running) broker
    report = await manager.start()
    assert report.ready and manager.ready
    assert_invariants(rig, approved.request.client_order_id)


@pytest.mark.parametrize("point", CRASH_POINTS)
async def test_restarting_twice_changes_nothing(make_rig: Callable[..., Rig], point: str) -> None:
    rig = make_rig()
    await rig.start()
    approved = rig.approve()
    rig.faults.arm(point)
    with pytest.raises(SimulatedCrash):
        await rig.manager.submit(approved, adapter=ADAPTER)
    await rig.restart().start()
    snapshot = (
        len(rig.broker._orders),
        rig.position(),
        len(rig.live_stops()),
        list(rig.broker.calls),
    )  # noqa: SLF001
    await rig.restart().start()
    assert (
        len(rig.broker._orders),
        rig.position(),
        len(rig.live_stops()),
        list(rig.broker.calls),
    ) == snapshot  # noqa: SLF001
    assert_invariants(rig, approved.request.client_order_id)


async def test_an_approved_but_never_sent_order_is_rejected_not_sent_after_restart(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig()
    await rig.start()
    approved = rig.approve()
    rig.faults.arm("after_approved")
    with pytest.raises(SimulatedCrash):
        await rig.manager.submit(approved, adapter=ADAPTER)
    manager = rig.restart()
    report = await manager.start()
    order = manager.get_order(approved.request.client_order_id)
    assert order is not None and order.status is OrderStatus.REJECTED
    assert "before the order was sent" in (order.reject_reason or "")
    assert (
        report.abandoned_unsent == 1
        and rig.broker.calls.count(f"place:{approved.request.client_order_id}") == 0
    )


async def test_a_crash_after_the_broker_accepted_resolves_by_asking_not_resending(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig()
    await rig.start()
    approved = rig.approve()
    rig.faults.arm("after_send")
    with pytest.raises(SimulatedCrash):
        await rig.manager.submit(approved, adapter=ADAPTER)
    manager = rig.restart()
    report = await manager.start()
    cid = approved.request.client_order_id
    assert report.resolved_intents >= 1
    assert rig.broker.calls.count(f"place:{cid}") == 1  # never resent
    order = manager.get_order(cid)
    assert order is not None and order.status is OrderStatus.FILLED


async def test_the_same_approval_cannot_be_replayed_after_a_crash(
    make_rig: Callable[..., Rig],
) -> None:
    from bot.oms.errors import ApprovalRejectedError

    rig = make_rig()
    await rig.start()
    approved = rig.approve()
    rig.faults.arm("after_send")
    with pytest.raises(SimulatedCrash):
        await rig.manager.submit(approved, adapter=ADAPTER)
    manager = rig.restart()
    await manager.start()
    with pytest.raises(ApprovalRejectedError):  # the nonce was consumed in the journal
        await manager.submit(approved, adapter=ADAPTER)
    assert_invariants(rig, approved.request.client_order_id)


async def test_a_position_with_no_recoverable_stop_is_flattened_at_startup(
    make_rig: Callable[..., Rig],
) -> None:
    rig = make_rig()
    await rig.start()
    manager = rig.manager
    # a position appears with no entry order that could tell us its stop (e.g. a manual fix gone wrong)
    manager.store.set_position(
        ADAPTER,
        rig.spec.key,
        rig.spec.lot_size * 10,
        189,
        strategy_id="mystery",
        now=rig.h.clock.now(),
    )
    rig.broker._positions[rig.spec.key] = (rig.spec.lot_size * 10, 189)  # noqa: SLF001
    restarted = rig.restart()
    report = await restarted.start()
    assert rig.spec.key in report.flattened_unprotected
    assert rig.alerts("oms.unprotected_at_start")


async def test_a_crash_between_the_closing_fill_and_the_teardown_leaves_no_live_protection(
    make_rig: Callable[..., Rig],
) -> None:
    """BUG-022: the stop and target stayed working at the broker against a position that no longer existed (they would open a short)."""
    from decimal import Decimal as D  # noqa: PLC0415

    rig = make_rig(partial_steps=3)
    await rig.start()
    await rig.manager.submit(
        rig.approve(stop_price=D("176"), target_price=D("230")), adapter=ADAPTER
    )
    assert rig.position() > 0 and len(rig.live_stops()) == 1
    rig.faults.arm(
        "after_fill_recorded", after=2
    )  # the exit's fills arrive in fragments; die while booking them
    with pytest.raises(SimulatedCrash):
        await rig.manager.exit_position(ADAPTER, rig.spec.key, reason="test")
    manager = rig.restart()
    report = await manager.start()
    assert report.ready and rig.position() == 0
    assert rig.live_stops() == [], "a stop is still working against no position"
    assert [
        o for o in rig.broker_orders() if o.status.value in ("ACKNOWLEDGED", "PARTIALLY_FILLED")
    ] == []
    assert rig.alerts("oms.orphan_protection_cleared")


async def test_a_crash_after_replacing_a_cancelled_stop_never_leaves_two_live_stops(
    make_rig: Callable[..., Rig],
) -> None:
    """BUG-023: the stop the broker cancelled was replaced, the crash came before the protection row learnt the new id,
    and the restart placed a second stop next to the first (two stops that both fire sell twice the position)."""
    from decimal import Decimal as D  # noqa: PLC0415

    rig = make_rig()
    await rig.start()
    await rig.manager.submit(
        rig.approve(stop_price=D("176"), target_price=D("230")), adapter=ADAPTER
    )
    (stop,) = rig.live_stops()
    await rig.broker.cancel_order(stop.broker_order_id)  # the broker drops our stop on its own
    rig.faults.arm("after_stop_placed")
    with pytest.raises(SimulatedCrash):
        await run_cycle(rig.manager)  # reconciliation notices the cancelled stop and replaces it
    assert len(rig.live_stops()) == 1  # replaced, but the protection row still names the dead one
    manager = rig.restart()
    report = await manager.start()
    assert report.ready
    live = rig.live_stops()
    assert len(live) == 1 and live[0].quantity == abs(rig.position()), f"{len(live)} live stops"
