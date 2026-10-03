from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import httpx
import pytest

from bot.brokers.angelone import AngelOneAdapter
from bot.brokers.angelone.adapter import status_for
from bot.brokers.base import (
    AdapterError,
    AmbiguousError,
    AuthError,
    OrderChanges,
    OrderRejectedError,
    RateLimitError,
    TransientError,
)
from bot.brokers.india import jwt_expiry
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
from tests.brokers.fakes.angelone import IP, PRIVATE_KEY, RELIANCE_TOKEN, FakeAngelOne, make_jwt
from tests.brokers.fakes.angelone import fail as fail_response

NOW = datetime(2026, 10, 1, 14, 0, tzinfo=UTC)  # 19:30 IST
JWT = make_jwt(NOW + timedelta(hours=8))
FAST = RateLimiter({"default": RateSpec(D(10_000), 10_000), "orders": RateSpec(D(10_000), 10_000)})


def build(fake: FakeAngelOne, token: str = JWT, **over: Any) -> AngelOneAdapter:
    kw: dict[str, Any] = {
        "client_code": "A1234",
        "local_ip": IP[0],
        "public_ip": IP[1],
        "mac_address": IP[2],
        "transport": fake.transport,
        "clock": FixedClock(NOW),
        "limiter": FAST,
        "poll_seconds": 0.001,
    }
    kw.update(over)
    return AngelOneAdapter(PRIVATE_KEY, Secret(token), **kw)


async def make(token: str = JWT) -> tuple[AngelOneAdapter, FakeAngelOne]:
    fake = FakeAngelOne(JWT)
    adapter = build(fake, token)
    await adapter.connect()
    return adapter, fake


async def request(adapter: AngelOneAdapter, **over: Any) -> OrderRequest:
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
        "XNSE:NIFTY27OCT26FUT",
        "XNSE:NIFTY27OCT2625000CE",
    }
    rel = specs["XNSE:RELIANCE"]
    assert rel.tokens["angelone"] == "NSE|2885" and rel.lot_size == 1
    assert rel.tick_table is not None and rel.tick_table.tick_for(D(2500)) == D("0.05")
    fut = specs["XNSE:NIFTY27OCT26FUT"]
    assert fut.instrument.asset_class is AssetClass.FUTURE and fut.lot_size == 75
    assert fut.instrument.expiry is not None and fut.instrument.expiry.isoformat() == "2026-10-27"
    opt = specs["XNSE:NIFTY27OCT2625000CE"]
    assert opt.instrument.strike == D(25000) and opt.instrument.asset_class is AssetClass.OPTION


async def test_master_failure_is_transient() -> None:
    fake = FakeAngelOne(JWT)
    fake.master_status = 503
    adapter = build(fake)
    with pytest.raises(TransientError):
        await adapter.connect()
    await adapter.aclose()


async def test_session_expiry_comes_from_the_jwt() -> None:
    adapter, _ = await make()
    assert adapter.session_expires_at == datetime.fromtimestamp(
        int((NOW + timedelta(hours=8)).timestamp()), UTC
    )
    assert (await adapter.health()).session_expires_at == adapter.session_expires_at
    stale = build(FakeAngelOne(JWT), make_jwt(NOW - timedelta(minutes=1)))
    with pytest.raises(AuthError, match="expired"):
        await stale.connect()
    await stale.aclose()
    assert jwt_expiry("not-a-jwt") is None


async def test_bad_session_is_an_auth_error_even_with_http_200() -> None:
    fake = FakeAngelOne(JWT)
    with pytest.raises(AuthError):
        await build(fake, make_jwt(NOW + timedelta(hours=1))).connect()


async def test_required_headers_are_sent() -> None:
    adapter, fake = await make()
    h = fake.sent_headers[-1]
    assert (
        h["x-clientlocalip"] == IP[0]
        and h["x-clientpublicip"] == IP[1]
        and h["x-macaddress"] == IP[2]
    )
    assert (
        h["x-privatekey"] == PRIVATE_KEY and h["x-usertype"] == "USER" and h["x-sourceid"] == "WEB"
    )
    assert JWT not in repr(adapter)


async def test_place_order_documented_fields_and_ordertag_round_trip() -> None:
    adapter, fake = await make()
    req = await request(adapter, limit_price=D("2000.05"))
    ack = await adapter.place_order(req)
    sent = fake.orders[ack.broker_order_id or ""]["_bag"]
    assert (
        sent["ordertag"] == adapter.client_ref(req.client_order_id)
        and sent["symboltoken"] == RELIANCE_TOKEN
    )
    assert sent["tradingsymbol"] == "RELIANCE-EQ"
    assert (
        sent["producttype"] == "DELIVERY"
        and sent["ordertype"] == "LIMIT"
        and sent["duration"] == "DAY"
    )
    assert (
        sent["transactiontype"] == "BUY" and sent["price"] == "2000.05" and sent["quantity"] == "10"
    )
    assert sent["exchange"] == "NSE" and sent["variety"] == "NORMAL"
    found = await adapter.order_status(req.client_order_id)
    assert (
        found is not None
        and found.client_ref == adapter.client_ref(req.client_order_id)
        and found.status is OrderStatus.ACKNOWLEDGED
    )


async def test_products_and_stop_orders() -> None:
    adapter, fake = await make()
    mis = await adapter.place_order(
        await request(adapter, product=ProductType.MIS, limit_price=D("1999"))
    )
    assert fake.orders[mis.broker_order_id or ""]["_bag"]["producttype"] == "INTRADAY"
    sl = await adapter.place_order(
        await request(
            adapter,
            order_type=OrderType.STOP,
            side=Side.SELL,
            limit_price=None,
            stop_price=D("2400"),
            time_in_force=TimeInForce.IOC,
        )
    )
    bag = fake.orders[sl.broker_order_id or ""]["_bag"]
    assert (
        bag["ordertype"] == "STOPLOSS_MARKET"
        and bag["variety"] == "STOPLOSS"
        and bag["triggerprice"] == "2400"
    )
    assert bag["duration"] == "IOC"


async def test_unsupported_shapes_are_refused_before_any_order_call() -> None:
    adapter, fake = await make()
    reqs = [
        await request(adapter, time_in_force=TimeInForce.GTC),
        await request(
            adapter, order_type=OrderType.TRAILING_STOP, limit_price=None, trail_amount=D(5)
        ),
    ]
    for r in reqs:
        with pytest.raises(OrderRejectedError):
            await adapter.place_order(r)
    assert not [c for c in fake.calls if c[1].endswith("placeOrder")]


async def test_duplicate_guard_ambiguous_send_and_business_rejection() -> None:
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
    fake.fail_next, fake.fail_only = (
        [fail_response("Price must be 0 for market orders", "AB1010")],
        "POST",
    )
    bad = await request(adapter, limit_price=D("1970"))
    with pytest.raises(OrderRejectedError) as rejected:
        await adapter.place_order(bad)
    assert rejected.value.code == "AB1010" and len(fake.orders) == 2


async def test_unexplained_status_false_on_a_mutating_call_is_ambiguous() -> None:
    adapter, fake = await make()
    fake.fail_next, fake.fail_only = (
        [httpx.Response(200, json={"status": False, "message": "Something went wrong"})],
        "POST",
    )
    with pytest.raises(AmbiguousError):
        await adapter.place_order(await request(adapter, limit_price=D("1980")))


async def test_rate_limit_text_and_http_429() -> None:
    adapter, fake = await make()
    fake.fail_next, fake.fail_only = (
        [
            httpx.Response(
                200,
                json={
                    "status": False,
                    "message": "Access denied because of exceeding access rate",
                    "errorcode": "AB1004",
                },
            )
        ],
        "GET",
    )
    with pytest.raises(RateLimitError):
        await adapter.positions()
    fake.fail_next = [httpx.Response(429)]
    with pytest.raises(RateLimitError):
        await adapter.positions()


async def test_marketable_order_fills_with_real_trade_id_and_position() -> None:
    adapter, fake = await make()
    req = await request(adapter, limit_price=D("2501"))
    await adapter.place_order(req)
    status = await adapter.order_status(req.client_order_id)
    assert (
        status is not None
        and status.status is OrderStatus.FILLED
        and status.avg_fill_price == D("2500.00")
    )
    fills = await adapter.executions_since(NOW - timedelta(days=1))
    assert (
        len(fills) == 1
        and fills[0].fill_id.startswith("F")
        and fills[0].client_order_id == adapter.client_ref(req.client_order_id)
    )
    assert fills[0].quantity == 10 and fills[0].price == D("2500.00")
    assert [(p.instrument.key, p.quantity) for p in await adapter.positions()] == [
        ("XNSE:RELIANCE", D(10))
    ]
    assert fake.positions[RELIANCE_TOKEN]["qty"] == 10


async def test_modify_and_cancel() -> None:
    adapter, _ = await make()
    req = await request(adapter)
    ack = await adapter.place_order(req)
    await adapter.modify_order(ack.broker_order_id or "", OrderChanges(limit_price=D("1999.50")))
    status = await adapter.order_status(req.client_order_id)
    assert status is not None and status.limit_price == D("1999.50")
    await adapter.cancel_order(ack.broker_order_id or "")
    done = await adapter.order_status(req.client_order_id)
    assert done is not None and done.status is OrderStatus.CANCELLED
    with pytest.raises(OrderRejectedError):
        await adapter.cancel_order(ack.broker_order_id or "")


def test_status_vocabulary() -> None:
    assert status_for("complete", D(10)) is OrderStatus.FILLED
    assert status_for("open", D(0)) is OrderStatus.ACKNOWLEDGED
    assert status_for("open", D(4)) is OrderStatus.PARTIALLY_FILLED
    assert status_for("trigger pending", D(0)) is OrderStatus.ACKNOWLEDGED
    assert status_for("validation pending", D(0)) is OrderStatus.SUBMITTING
    assert status_for("cancelled", D(0)) is OrderStatus.CANCELLED
    assert status_for("rejected", D(0)) is OrderStatus.REJECTED
    assert status_for("something new", D(0)) is OrderStatus.UNKNOWN


async def test_account_quotes_history() -> None:
    adapter, _ = await make()
    s = await adapter.account_summary()
    assert (
        s.equity.amount == D("100000.75")
        and s.equity.currency == "INR"
        and s.margin_available.amount == D("90000.50")
    )
    inst = next(i for i in await adapter.instrument_master() if i.key == "XNSE:RELIANCE").instrument
    q = await anext(adapter.stream_quotes([inst]))
    assert q.bid == D("2499.90") and q.ask == D("2500.00") and q.bid_size == 100
    bars = await adapter.history(inst, Timeframe.D1, datetime(2026, 9, 1, tzinfo=UTC), NOW)
    assert len(bars) == 4 and all(b.low <= b.close <= b.high for b in bars)
    with pytest.raises(AdapterError):
        await adapter.history(inst, Timeframe.H4, datetime(2026, 9, 1, tzinfo=UTC), NOW)


async def test_calls_before_connect_are_not_sent() -> None:
    fake = FakeAngelOne(JWT)
    adapter = build(fake)
    with pytest.raises(TransientError):
        await adapter.positions()
    assert fake.calls == []
    await adapter.aclose()
