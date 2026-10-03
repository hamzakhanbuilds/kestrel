from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import httpx
import pytest

from bot.brokers.base import (
    AdapterError,
    AmbiguousError,
    AuthError,
    OrderChanges,
    OrderRejectedError,
    RateLimitError,
    TransientError,
)
from bot.brokers.dhan import DhanAdapter
from bot.brokers.dhan.adapter import status_for
from bot.brokers.ratelimit import RateLimiter, RateSpec
from bot.core.clock import FixedClock
from bot.core.enums import (
    AssetClass,
    Mode,
    OrderStatus,
    OrderType,
    ProductType,
    Side,
    Timeframe,
    TimeInForce,
)
from bot.core.ids import new_client_order_id
from bot.core.orders import OrderRequest
from bot.core.secrets import Secret
from tests.brokers.fakes.angelone import make_jwt
from tests.brokers.fakes.dhan import CLIENT_ID, RELIANCE_ID, FakeDhan, derr

NOW = datetime(2026, 10, 1, 14, 0, tzinfo=UTC)  # 19:30 IST
JWT = make_jwt(NOW + timedelta(hours=20))
FAST = RateLimiter(
    {
        "default": RateSpec(D(10_000), 10_000),
        "orders": RateSpec(D(10_000), 10_000),
        "quotes": RateSpec(D(10_000), 10_000),
    }
)


def build(fake: FakeDhan, token: str = JWT) -> DhanAdapter:
    return DhanAdapter(
        CLIENT_ID,
        Secret(token),
        transport=fake.transport,
        clock=FixedClock(NOW),
        limiter=FAST,
        poll_seconds=0.001,
    )


async def make(token: str = JWT) -> tuple[DhanAdapter, FakeDhan]:
    fake = FakeDhan(JWT)
    adapter = build(fake, token)
    await adapter.connect()
    return adapter, fake


async def request(adapter: DhanAdapter, **over: Any) -> OrderRequest:
    spec = next(s for s in await adapter.instrument_master() if s.key == "XNSE:RELIANCE")
    base: dict[str, Any] = {
        "client_order_id": new_client_order_id(Mode.PAPER),
        "mode": Mode.PAPER,
        "instrument": spec.instrument,
        "side": Side.BUY,
        "order_type": OrderType.LIMIT,
        "quantity": D(10),
        "limit_price": D("2000.00"),
        "product": ProductType.CNC,
        "time_in_force": TimeInForce.DAY,
        "strategy_id": "t",
        "strategy_version": "1",
        "created_at": NOW,
    }
    base.update(over)
    return OrderRequest(**base)


async def test_instrument_master() -> None:
    adapter, _ = await make()
    specs = {s.key: s for s in await adapter.instrument_master()}
    assert set(specs) == {
        "XNSE:RELIANCE",
        "XNSE:TCS",
        "XNSE:NIFTY-Oct2026-FUT",
        "XNSE:NIFTY-Oct2026-25000-CE",
    }
    rel = specs["XNSE:RELIANCE"]
    assert rel.tokens["dhan"] == "NSE_EQ|2885" and rel.lot_size == 1
    assert rel.tick_table is not None and rel.tick_table.tick_for(D(2500)) == D("0.05")
    fut = specs["XNSE:NIFTY-Oct2026-FUT"]
    assert fut.instrument.asset_class is AssetClass.FUTURE and fut.lot_size == 75
    assert fut.instrument.expiry is not None and fut.instrument.expiry.isoformat() == "2026-10-27"
    assert specs["XNSE:NIFTY-Oct2026-25000-CE"].instrument.strike == D(25000)


async def test_master_failure_is_transient() -> None:
    fake = FakeDhan(JWT)
    fake.master_status = 503
    adapter = build(fake)
    with pytest.raises(TransientError):
        await adapter.connect()
    await adapter.aclose()


async def test_expiry_from_jwt_and_auth_errors() -> None:
    adapter, _ = await make()
    assert adapter.session_expires_at == datetime.fromtimestamp(
        int((NOW + timedelta(hours=20)).timestamp()), UTC
    )
    assert (await adapter.health()).ok
    with pytest.raises(AuthError, match="expired"):
        await build(FakeDhan(JWT), make_jwt(NOW - timedelta(minutes=1))).connect()
    with pytest.raises(AuthError):
        await build(
            FakeDhan(JWT), make_jwt(NOW + timedelta(hours=1))
        ).connect()  # DH-901 from the server


async def test_place_order_documented_fields() -> None:
    adapter, fake = await make()
    req = await request(adapter, limit_price=D("2000.05"))
    ack = await adapter.place_order(req)
    sent = fake.orders[ack.broker_order_id or ""]["_bag"]
    assert (
        sent["correlationId"] == adapter.client_ref(req.client_order_id)
        and len(sent["correlationId"]) <= 30
    )
    assert (
        sent["dhanClientId"] == CLIENT_ID
        and sent["securityId"] == RELIANCE_ID
        and sent["exchangeSegment"] == "NSE_EQ"
    )
    assert (
        sent["productType"] == "CNC" and sent["orderType"] == "LIMIT" and sent["validity"] == "DAY"
    )
    assert sent["transactionType"] == "BUY" and sent["price"] == 2000.05 and sent["quantity"] == 10
    found = await adapter.order_status(req.client_order_id)  # via /orders/external/{correlation-id}
    assert found is not None and found.status is OrderStatus.ACKNOWLEDGED
    assert ("GET", f"/v2/orders/external/{sent['correlationId']}") in fake.calls
    assert await adapter.order_status(new_client_order_id(Mode.PAPER)) is None


async def test_products_and_stop_orders() -> None:
    adapter, fake = await make()
    mis = await adapter.place_order(
        await request(adapter, product=ProductType.MIS, limit_price=D("1999"))
    )
    assert fake.orders[mis.broker_order_id or ""]["_bag"]["productType"] == "INTRADAY"
    sl = await adapter.place_order(
        await request(
            adapter,
            order_type=OrderType.STOP,
            side=Side.SELL,
            limit_price=None,
            stop_price=D("2400"),
        )
    )
    bag = fake.orders[sl.broker_order_id or ""]["_bag"]
    assert bag["orderType"] == "STOP_LOSS_MARKET" and bag["triggerPrice"] == 2400


async def test_unsupported_shapes_refused_before_any_order_call() -> None:
    adapter, fake = await make()
    for r in [
        await request(adapter, time_in_force=TimeInForce.GTC),
        await request(
            adapter, order_type=OrderType.TRAILING_STOP, limit_price=None, trail_amount=D(5)
        ),
    ]:
        with pytest.raises(OrderRejectedError):
            await adapter.place_order(r)
    assert ("POST", "/v2/orders") not in fake.calls


async def test_duplicate_guard_ambiguity_rejection_and_rate_limit() -> None:
    adapter, fake = await make()
    req = await request(adapter)
    await adapter.place_order(req)
    with pytest.raises(OrderRejectedError) as dup:
        await adapter.place_order(req)
    assert dup.value.code == "DUPLICATE" and len(fake.orders) == 1
    fake.accept_then_drop = True
    lost = await request(adapter, limit_price=D("1990"))
    with pytest.raises(AmbiguousError):
        await adapter.place_order(lost)
    assert await adapter.order_status(lost.client_order_id) is not None and len(fake.orders) == 2
    fake.fail_next, fake.fail_only = [derr("DH-906", "Incorrect order request")], "POST"
    with pytest.raises(OrderRejectedError) as bad:
        await adapter.place_order(await request(adapter, limit_price=D("1980")))
    assert bad.value.code == "DH-906"
    fake.fail_next, fake.fail_only = [derr("DH-904", "Too many requests", 429)], None
    with pytest.raises(RateLimitError):
        await adapter.positions()
    fake.fail_next, fake.fail_only = [httpx.Response(500)], "POST"
    with pytest.raises(AmbiguousError):
        await adapter.place_order(await request(adapter, limit_price=D("1970")))


async def test_marketable_order_fills_with_exchange_trade_id() -> None:
    adapter, _ = await make()
    req = await request(adapter, limit_price=D("2501"))
    await adapter.place_order(req)
    status = await adapter.order_status(req.client_order_id)
    assert (
        status is not None
        and status.status is OrderStatus.FILLED
        and status.avg_fill_price == D("2500.0")
    )
    fills = await adapter.executions_since(NOW - timedelta(days=1))
    assert len(fills) == 1 and fills[0].fill_id.startswith("X")
    assert (
        fills[0].client_order_id == adapter.client_ref(req.client_order_id)
        and fills[0].quantity == 10
    )
    assert [(p.instrument.key, p.quantity) for p in await adapter.positions()] == [
        ("XNSE:RELIANCE", D(10))
    ]


async def test_modify_and_cancel() -> None:
    adapter, _ = await make()
    req = await request(adapter)
    ack = await adapter.place_order(req)
    await adapter.modify_order(ack.broker_order_id or "", OrderChanges(limit_price=D("1999.5")))
    status = await adapter.order_status(req.client_order_id)
    assert status is not None and status.limit_price == D("1999.5")
    await adapter.cancel_order(ack.broker_order_id or "")
    done = await adapter.order_status(req.client_order_id)
    assert done is not None and done.status is OrderStatus.CANCELLED
    with pytest.raises(OrderRejectedError):
        await adapter.cancel_order(ack.broker_order_id or "")


def test_status_vocabulary() -> None:
    assert status_for("TRADED", D(10)) is OrderStatus.FILLED
    assert status_for("PART_TRADED", D(3)) is OrderStatus.PARTIALLY_FILLED
    assert status_for("PENDING", D(0)) is OrderStatus.ACKNOWLEDGED
    assert status_for("TRIGGERED", D(0)) is OrderStatus.ACKNOWLEDGED
    assert status_for("TRANSIT", D(0)) is OrderStatus.SUBMITTING
    assert status_for("CANCELLED", D(0)) is OrderStatus.CANCELLED
    assert status_for("EXPIRED", D(0)) is OrderStatus.CANCELLED
    assert status_for("REJECTED", D(0)) is OrderStatus.REJECTED
    assert status_for("CLOSED", D(0)) is OrderStatus.UNKNOWN


async def test_account_quotes_history() -> None:
    adapter, _ = await make()
    s = await adapter.account_summary()
    assert (
        s.equity.amount == D("100000.75")
        and s.margin_available.amount == D("90000.5")
        and s.equity.currency == "INR"
    )
    inst = next(i for i in await adapter.instrument_master() if i.key == "XNSE:RELIANCE").instrument
    q = await anext(adapter.stream_quotes([inst]))
    assert q.bid == D("2499.9") and q.ask == D("2500.0") and q.bid_size == 100
    daily = await adapter.history(inst, Timeframe.D1, datetime(2026, 9, 1, tzinfo=UTC), NOW)
    intraday = await adapter.history(inst, Timeframe.M5, datetime(2026, 9, 1, tzinfo=UTC), NOW)
    assert len(daily) == 4 and len(intraday) == 4 and all(b.low <= b.close <= b.high for b in daily)
    with pytest.raises(AdapterError):
        await adapter.history(inst, Timeframe.M30, datetime(2026, 9, 1, tzinfo=UTC), NOW)


async def test_calls_before_connect_are_not_sent() -> None:
    fake = FakeDhan(JWT)
    adapter = build(fake)
    with pytest.raises(TransientError):
        await adapter.positions()
    assert fake.calls == []
    await adapter.aclose()
