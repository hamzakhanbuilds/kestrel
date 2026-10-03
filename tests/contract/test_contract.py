"""The adapter contract (TASK 3 B.1).  Every adapter must pass every test here against its
paper/sandbox account.  Adapters without credentials are skipped, not failed.

To add an adapter: write a provider in ``providers.py`` returning a ``ContractEnv`` (see
``docs/adapter-sdk.md``) and add it to ``PROVIDERS``.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from bot.brokers.base import (
    AdapterError,
    BrokerAdapter,
    HealthStatus,
    OrderChanges,
    OrderRejectedError,
    RateLimitError,
    TransientError,
)
from bot.core.enums import Capability, OrderStatus, OrderType, Side
from bot.core.ids import new_client_order_id
from bot.core.orders import OrderRequest
from tests.contract.env import ContractEnv
from tests.contract.providers import PROVIDERS

WORKING = {OrderStatus.ACKNOWLEDGED, OrderStatus.PARTIALLY_FILLED, OrderStatus.SUBMITTING}


@pytest.fixture(params=sorted(PROVIDERS))
async def env(request: pytest.FixtureRequest) -> AsyncIterator[ContractEnv]:
    environment = await PROVIDERS[request.param]()  # skips here if credentials are missing
    await environment.adapter.connect()
    if environment.prepare:
        await environment.prepare()
    yield environment
    try:
        for order in await environment.adapter.open_orders():
            await environment.adapter.cancel_order(order.broker_order_id)
    except AdapterError:
        pass
    if environment.cleanup:
        await environment.cleanup()
    await environment.adapter.disconnect()


def tick_of(env: ContractEnv, price: D) -> D:
    table = env.spec.tick_table
    return table.tick_for(price) if table else D("0.01")


def limit_request(
    env: ContractEnv, *, side: Side = Side.BUY, far: bool = True, cid: str | None = None
) -> OrderRequest:
    price = env.reference_price
    if far:
        price = price * (1 - env.far_offset) if side is Side.BUY else price * (1 + env.far_offset)
    else:  # marketable: through the far touch
        price = price * D("1.02") if side is Side.BUY else price * D("0.98")
    tick = tick_of(env, price)
    price = (price / tick).to_integral_value() * tick
    return OrderRequest(
        client_order_id=cid or new_client_order_id(env.mode),
        mode=env.mode,
        instrument=env.spec.instrument,
        side=side,
        order_type=OrderType.LIMIT,
        quantity=env.quantity,
        limit_price=price,
        product=env.product,
        strategy_id="contract",
        strategy_version="1",
        created_at=datetime.now(UTC),
    )


async def test_identity_and_capabilities(env: ContractEnv) -> None:
    a: BrokerAdapter = env.adapter
    assert isinstance(a, BrokerAdapter)
    assert a.name and a.capabilities
    assert all(isinstance(c, Capability) for c in a.capabilities)
    assert Capability.PAPER in a.capabilities or env.name != "paper"


async def test_connect_and_health(env: ContractEnv) -> None:
    health = await env.adapter.health()
    assert isinstance(health, HealthStatus) and health.ok, health.detail
    assert health.checked_at.tzinfo is not None


async def test_account_summary(env: ContractEnv) -> None:
    acct = await env.adapter.account_summary()
    assert acct.equity.amount > 0
    assert acct.cash.currency == acct.equity.currency == acct.margin_available.currency
    assert acct.broker == env.adapter.name


async def test_positions_are_well_formed(env: ContractEnv) -> None:
    for pos in await env.adapter.positions():
        assert pos.quantity != 0 and pos.avg_price >= 0


async def test_instrument_master_contains_the_test_instrument(env: ContractEnv) -> None:
    specs = await env.adapter.instrument_master()
    assert specs and env.spec.key in {s.key for s in specs}
    mine = next(s for s in specs if s.key == env.spec.key)
    assert mine.lot_size > 0  # the tick table may legitimately come from the rule pack


async def test_place_modify_cancel_limit_order_far_from_market(env: ContractEnv) -> None:
    a = env.adapter
    req = limit_request(env)
    ack = await a.place_order(req)
    assert ack.client_order_id == req.client_order_id and ack.broker_order_id
    status = await a.order_status(req.client_order_id)
    assert status is not None and status.status in WORKING, status
    assert (
        status.client_ref == a.client_ref(req.client_order_id) and status.quantity == req.quantity
    )
    assert status.filled_quantity == 0
    assert a.client_ref(req.client_order_id) in {o.client_ref for o in await a.open_orders()}

    new_price = req.limit_price - tick_of(env, req.limit_price)  # type: ignore[operator]
    # a modify may give the order a NEW broker id (Alpaca): always continue with the id in the ack
    modify_ack = await a.modify_order(ack.broker_order_id, OrderChanges(limit_price=new_price))
    live_id = modify_ack.broker_order_id or ack.broker_order_id
    modified = await a.order_status(req.client_order_id)
    assert modified is not None and modified.limit_price == new_price

    await a.cancel_order(live_id)
    done = await a.order_status(req.client_order_id)
    assert done is not None and done.status is OrderStatus.CANCELLED
    assert a.client_ref(req.client_order_id) not in {o.client_ref for o in await a.open_orders()}


async def test_unknown_client_order_id_is_none(env: ContractEnv) -> None:
    assert await env.adapter.order_status(new_client_order_id(env.mode)) is None


async def test_duplicate_client_order_id_never_creates_a_second_order(env: ContractEnv) -> None:
    a = env.adapter
    req = limit_request(env)
    await a.place_order(req)
    with contextlib.suppress(OrderRejectedError):  # refusing the duplicate is fine
        await a.place_order(req)
    ref = a.client_ref(req.client_order_id)
    live = [o for o in await a.open_orders() if o.client_ref == ref]
    assert len(live) == 1, "a duplicate client_order_id produced a second working order"


async def test_marketable_order_fills_and_reports_the_fill(env: ContractEnv) -> None:
    if not env.can_force_fill:
        pytest.skip("paper market is closed right now")
    a = env.adapter
    before = {p.instrument.key: p.quantity for p in await a.positions()}
    req = limit_request(env, far=False)
    await a.place_order(req)
    status = None
    for _ in range(50):  # real sandboxes need a moment
        status = await a.order_status(req.client_order_id)
        if status and status.status is OrderStatus.FILLED:
            break
        await asyncio.sleep(0.2)
    assert (
        status is not None
        and status.status is OrderStatus.FILLED
        and status.filled_quantity == req.quantity
    )
    assert status.avg_fill_price is not None and status.avg_fill_price > 0
    after = {p.instrument.key: p.quantity for p in await a.positions()}
    assert after.get(env.spec.key, D(0)) - before.get(env.spec.key, D(0)) == req.quantity
    # flatten so the paper account is left as we found it
    close = limit_request(env, side=Side.SELL, far=False).model_copy(update={"reduce_only": True})
    await a.place_order(close)


async def test_forced_disconnect_and_reconnect(env: ContractEnv) -> None:
    if env.force_disconnect is None:
        pytest.skip("this environment cannot force a disconnect")
    a = env.adapter
    req = limit_request(env)
    await a.place_order(req)
    await env.force_disconnect()
    with pytest.raises(TransientError):  # calls fail as "did not reach the broker", never silently
        await a.account_summary()
    await a.connect()
    assert (await a.health()).ok
    survivor = await a.order_status(req.client_order_id)
    assert survivor is not None and survivor.status in WORKING  # state survives the reconnect


async def test_rate_limit_handling_never_raises_on_a_burst(env: ContractEnv) -> None:
    started = asyncio.get_event_loop().time()
    results = await asyncio.gather(
        *(env.adapter.health() for _ in range(25)), return_exceptions=True
    )
    assert not [r for r in results if isinstance(r, RateLimitError)], "adapter must throttle itself"
    assert all(isinstance(r, HealthStatus) for r in results), results
    assert asyncio.get_event_loop().time() - started < 60


async def test_history_returns_bars_in_order(env: ContractEnv) -> None:
    from bot.brokers.base import NotSupportedError
    from bot.core.enums import Timeframe

    end = env.now or datetime.now(UTC)
    start = end - timedelta(days=60)
    try:
        bars = await env.adapter.history(env.spec.instrument, Timeframe.D1, start, end)
    except NotSupportedError as exc:
        pytest.skip(f"{env.name} offers no history: {exc}")
    if env.now is not None:  # a fake with recorded data must return some
        assert bars, f"{env.name} returned no bars for the last 60 days"
    stamps = [b.exchange_ts for b in bars]
    assert stamps == sorted(stamps) and len(set(stamps)) == len(stamps)
    for b in bars:
        assert b.instrument_key == env.spec.key and start <= b.exchange_ts < end
        assert b.low <= min(b.open, b.close) and max(b.open, b.close) <= b.high and b.volume >= 0
