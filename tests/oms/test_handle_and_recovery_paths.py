"""Adapter handle (one reconnect owner, circuit, auth blocking) and recovery paths that must fail closed."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from decimal import Decimal as D
from typing import Any

import pytest

from bot.brokers.base import AuthError, HealthStatus, TransientError
from bot.oms.errors import AdapterBlockedError
from bot.oms.recovery import reconcile_adapter, startup_recovery
from tests.oms.rig import FAST, Rig
from tests.risk.harness import ADAPTER


async def test_an_auth_failure_blocks_every_later_call_until_unblocked(rig: Rig) -> None:
    await rig.start()
    handle = rig.manager.handle(ADAPTER)

    async def denied() -> None:
        raise AuthError("token revoked")

    with pytest.raises(AuthError):
        await handle.call(denied, op="x")
    assert handle.blocked_reason and not handle.usable and rig.alerts("oms.adapter_blocked")
    with pytest.raises(AdapterBlockedError):
        await handle.positions()
    handle.unblock()
    assert handle.usable and await handle.positions() == []


async def test_repeated_transient_failures_open_the_circuit(make_rig: Callable[..., Rig]) -> None:
    rig = make_rig(config=FAST.model_copy(update={"circuit_failures": 2}))
    await rig.start()
    handle = rig.manager.handle(ADAPTER)

    async def down() -> None:
        raise TransientError("connection refused")

    for _ in range(2):
        with pytest.raises(TransientError):
            await handle.call(down, op="x")
    assert not handle.usable
    with pytest.raises(AdapterBlockedError, match="circuit"):
        await handle.positions()


async def test_concurrent_reconnects_share_one_owner(rig: Rig) -> None:
    await rig.start()
    handle = rig.manager.handle(ADAPTER)
    await rig.broker.disconnect()
    calls = 0
    original = rig.broker.connect

    async def slow_connect() -> None:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        await original()

    rig.broker.connect = slow_connect  # type: ignore[method-assign]
    results = await asyncio.gather(*(handle.reconnect(attempts=1) for _ in range(5)))
    assert all(results) and calls == 1  # the others found it healthy after waiting for the owner


async def test_reconnect_with_bad_credentials_blocks_and_gives_up(rig: Rig) -> None:
    await rig.start()
    handle = rig.manager.handle(ADAPTER)
    await rig.broker.disconnect()

    async def refuse() -> None:
        raise AuthError("password changed")

    rig.broker.connect = refuse  # type: ignore[method-assign]
    assert await handle.reconnect(attempts=3) is False
    assert handle.blocked_reason and "authentication" in handle.blocked_reason


async def test_reconnect_gives_up_after_its_attempts(rig: Rig) -> None:
    await rig.start()
    handle = rig.manager.handle(ADAPTER)
    await rig.broker.disconnect()
    tries = 0

    async def flaky() -> None:
        nonlocal tries
        tries += 1
        raise TransientError("still down")

    async def unhealthy() -> HealthStatus:
        raise TransientError("no route")

    rig.broker.connect = flaky  # type: ignore[method-assign]
    rig.broker.health = unhealthy  # type: ignore[method-assign]
    assert await handle.reconnect(attempts=3) is False and tries == 3
    assert handle.blocked_reason is None  # transient trouble is not a block


async def test_a_position_without_a_recorded_stop_raises_a_critical_alert(rig: Rig) -> None:
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    rig.manager.store.delete_protection(ADAPTER, rig.spec.key)
    async with rig.manager.locks.hold(ADAPTER, rig.spec.key):
        await rig.manager.protection.sync(ADAPTER, rig.spec.key)
    assert [a.level.value for a in rig.alerts("oms.unprotected")] == ["critical"]


async def test_a_reversed_position_drops_the_stale_stop_and_alerts(rig: Rig) -> None:
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    held = rig.position()
    rig.manager.store.set_position(
        ADAPTER, rig.spec.key, -held, D("189"), strategy_id="t", now=rig.h.clock.now()
    )
    async with rig.manager.locks.hold(ADAPTER, rig.spec.key):
        await rig.manager.protection.sync(ADAPTER, rig.spec.key)
    assert rig.manager.store.protection(ADAPTER, rig.spec.key) is None
    assert rig.alerts("oms.unprotected") and rig.live_stops() == []


async def test_a_protective_stop_cancelled_at_the_broker_is_put_back(rig: Rig) -> None:
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    (stop,) = rig.live_stops()
    await rig.broker.cancel_order(stop.broker_order_id)  # someone cancelled it in the broker's app
    assert rig.live_stops() == []
    await reconcile_adapter(rig.manager, ADAPTER)
    (again,) = rig.live_stops()
    assert again.quantity == rig.position()


async def test_an_adapter_that_cannot_connect_at_start_is_blocked_and_flagged(rig: Rig) -> None:
    await rig.broker.disconnect()

    async def refuse() -> None:
        raise TransientError("down")

    rig.broker.connect = refuse  # type: ignore[method-assign]
    report = await startup_recovery(rig.manager)
    assert ADAPTER in report.failed_adapters
    assert not rig.manager.handle(ADAPTER).usable
    assert rig.h.system.reconciliation.reason(ADAPTER) is not None


async def test_an_unreadable_instrument_master_at_start_fails_that_adapter(rig: Rig) -> None:
    async def broken() -> Any:
        raise TransientError("instrument file unavailable")

    rig.broker.instrument_master = broken  # type: ignore[method-assign]
    report = await startup_recovery(rig.manager)
    assert "instrument master" in report.failed_adapters[ADAPTER]


async def test_an_orphan_that_cannot_be_cancelled_is_a_mismatch(rig: Rig) -> None:
    from bot.core.enums import Mode, OrderType, Side
    from bot.core.ids import new_client_order_id
    from bot.core.orders import OrderRequest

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

    async def cannot(broker_order_id: str) -> None:
        raise TransientError("cancel endpoint down")

    rig.broker.cancel_order = cannot  # type: ignore[method-assign]
    report = await reconcile_adapter(rig.manager, ADAPTER)
    assert [m.kind for m in report.mismatches] == ["orphan_order"]
    assert rig.h.system.reconciliation.reason(ADAPTER) is not None


async def test_reconnect_treats_an_adapter_that_blows_up_as_unreachable_not_as_a_crash(
    make_rig: Callable[..., Rig],
) -> None:
    """BUG-001 pattern: a non-AdapterError from health() or connect() escaped the one place that reconnects."""
    rig = make_rig()
    await rig.start()
    handle = rig.manager.handle(ADAPTER)

    async def broken_health() -> object:
        raise KeyError("status")

    async def broken_connect() -> None:
        raise RuntimeError("socket library bug")

    rig.broker.health = broken_health  # type: ignore[method-assign]
    rig.broker.connect = broken_connect  # type: ignore[method-assign]
    assert await handle.reconnect(attempts=2) is False  # reported, never raised
