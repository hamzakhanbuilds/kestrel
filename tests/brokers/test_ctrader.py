from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest
import websockets

from bot.brokers.base import (
    AdapterError,
    AmbiguousError,
    AuthError,
    OrderChanges,
    OrderRejectedError,
    RateLimitError,
    TransientError,
)
from bot.brokers.ctrader import CtraderAdapter, WebSocketJsonConnection
from bot.brokers.ctrader import adapter as a
from bot.brokers.ctrader.adapter import map_error, status_for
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
from tests.brokers.fakes.ctrader import (
    CLIENT_ID,
    CTID,
    EURUSD,
    SECRET,
    TOKEN,
    FakeCtraderConnection,
)

NOW = datetime(2026, 9, 21, 14, 0, tzinfo=UTC)
FAST = RateLimiter({"default": RateSpec(D(10_000), 10_000), "history": RateSpec(D(10_000), 10_000)})


def build(conn: FakeCtraderConnection, **over: Any) -> CtraderAdapter:
    kw: dict[str, Any] = {
        "client_id": CLIENT_ID,
        "client_secret": Secret(SECRET),
        "access_token": Secret(TOKEN),
        "ctid_account_id": CTID,
        "token_expires_at": NOW + timedelta(days=20),
        "paper": True,
        "clock": FixedClock(NOW),
        "limiter": FAST,
        "poll_seconds": 0.001,
    }
    kw.update(over)
    return CtraderAdapter(conn, **kw)


async def make(**over: Any) -> tuple[CtraderAdapter, FakeCtraderConnection]:
    conn = FakeCtraderConnection()
    adapter = build(conn, **over)
    await adapter.connect()
    return adapter, conn


async def request(adapter: CtraderAdapter, **over: Any) -> OrderRequest:
    spec = next(s for s in await adapter.instrument_master() if s.key == "FOREX:EURUSD")
    base: dict[str, Any] = {
        "client_order_id": new_client_order_id(Mode.PAPER),
        "mode": Mode.PAPER,
        "instrument": spec.instrument,
        "side": Side.BUY,
        "order_type": OrderType.LIMIT,
        "quantity": D(10_000),
        "limit_price": D("1.08000"),
        "product": ProductType.MARGIN,
        "time_in_force": TimeInForce.GTC,
        "strategy_id": "t",
        "strategy_version": "1",
        "created_at": NOW,
    }
    base.update(over)
    return OrderRequest(**base)


async def test_instrument_master_fx_only_with_volume_rules() -> None:
    adapter, _ = await make()
    specs = {s.key: s for s in await adapter.instrument_master()}
    assert set(specs) == {
        "FOREX:EURUSD",
        "FOREX:GBPUSD",
    }  # the CFD and the disabled symbol are skipped
    eur = specs["FOREX:EURUSD"]
    assert (
        eur.instrument.asset_class is AssetClass.FX
        and eur.instrument.currency == "USD"
        and eur.allows_short
    )
    assert (
        eur.lot_size == 1000 and eur.min_quantity == 1000 and eur.freeze_quantity == D(100_000_000)
    )
    assert eur.tick_table is not None and eur.tick_table.tick_for(D("1.085")) == D("0.00001")
    narrowed = build(FakeCtraderConnection(), symbols=["GBPUSD"])
    await narrowed.connect()
    assert [s.key for s in await narrowed.instrument_master()] == ["FOREX:GBPUSD"]


async def test_login_sequence_and_credentials() -> None:
    adapter, conn = await make()
    assert [t for t, _ in conn.requests[:3]] == [a.APP_AUTH, a.ACCOUNT_AUTH, a.TRADER]
    assert (await adapter.health()).ok
    with pytest.raises(AuthError):
        await build(FakeCtraderConnection(), client_secret=Secret("bad")).connect()
    with pytest.raises(AuthError):
        await build(FakeCtraderConnection(), access_token=Secret("bad")).connect()
    with pytest.raises(AuthError, match="expired"):
        await build(FakeCtraderConnection(), token_expires_at=NOW - timedelta(seconds=1)).connect()


async def test_hedging_or_unknown_account_types_are_refused() -> None:
    with pytest.raises(AuthError, match="not NETTED"):
        await build(FakeCtraderConnection(account_type=0)).connect()
    with pytest.raises(AuthError, match="netting_confirmed"):
        await build(FakeCtraderConnection(account_type=None)).connect()
    ok = build(FakeCtraderConnection(account_type=None), netting_confirmed=True)
    await ok.connect()


async def test_place_order_volume_scaling_reference_and_status() -> None:
    adapter, conn = await make()
    req = await request(adapter)
    ack = await adapter.place_order(req)
    sent = next(p for t, p in conn.requests if t == a.NEW_ORDER)
    assert (
        sent["volume"] == 1_000_000
        and sent["symbolId"] == EURUSD
        and sent["tradeSide"] == 1
        and sent["orderType"] == 2
    )  # 0.01-unit volume
    assert (
        sent["clientOrderId"] == req.client_order_id
        and sent["limitPrice"] == 1.08
        and sent["timeInForce"] == 2
    )
    found = await adapter.order_status(req.client_order_id)
    assert (
        found is not None
        and found.broker_order_id == ack.broker_order_id
        and found.status is OrderStatus.ACKNOWLEDGED
    )
    assert (
        found.quantity == 10_000
        and found.limit_price == D("1.08")
        and found.client_ref == req.client_order_id
    )
    assert await adapter.order_status(new_client_order_id(Mode.PAPER)) is None


async def test_order_shapes_validation_and_rejection_codes() -> None:
    adapter, conn = await make()
    for r in [
        await request(adapter, time_in_force=TimeInForce.GTD, expire_at=NOW + timedelta(days=1)),
        await request(adapter, quantity=D(10_500)),
        await request(
            adapter, order_type=OrderType.TRAILING_STOP, limit_price=None, trail_amount=D("0.001")
        ),
    ]:
        with pytest.raises(OrderRejectedError):
            await adapter.place_order(r)
    assert not [t for t, _ in conn.requests if t == a.NEW_ORDER]
    stop = await adapter.place_order(
        await request(
            adapter,
            order_type=OrderType.STOP,
            side=Side.SELL,
            limit_price=None,
            stop_price=D("1.07"),
        )
    )
    assert conn.orders[int(stop.broker_order_id or "0")]["stopPrice"] == 1.07
    conn.script = [
        (a.ORDER_ERROR_EVENT, {"errorCode": "TRADING_BAD_PRICE", "description": "off market"})
    ]
    with pytest.raises(OrderRejectedError) as bad:
        await adapter.place_order(await request(adapter, limit_price=D("1.0")))
    assert bad.value.code == "TRADING_BAD_PRICE"


async def test_duplicate_guard_ambiguity_and_throttling() -> None:
    adapter, conn = await make()
    req = await request(adapter)
    await adapter.place_order(req)
    with pytest.raises(OrderRejectedError) as dup:
        await adapter.place_order(req)
    assert dup.value.code == "DUPLICATE" and len(conn.orders) == 1
    conn.drop_reply_after_apply = True
    lost = await request(adapter, limit_price=D("1.0750"))
    with pytest.raises(AmbiguousError):
        await adapter.place_order(lost)
    assert await adapter.order_status(lost.client_order_id) is not None and len(conn.orders) == 2
    conn.script = [(a.ERROR_RES, {"errorCode": "REQUEST_FREQUENCY_EXCEEDED", "retryAfter": 3})]
    with pytest.raises(RateLimitError) as rate:
        await adapter.account_summary()
    assert rate.value.retry_after == timedelta(seconds=3)
    conn.script = [AmbiguousError("timeout")]
    with pytest.raises(AmbiguousError):
        await adapter.place_order(await request(adapter, limit_price=D("1.07")))


async def test_marketable_order_fills_deals_and_net_position() -> None:
    adapter, conn = await make()
    req = await request(adapter, limit_price=D("1.09"), order_type=OrderType.LIMIT)
    ack = await adapter.place_order(req)
    assert ack.status is OrderStatus.FILLED
    done = await adapter.order_status(req.client_order_id)
    assert (
        done is not None
        and done.status is OrderStatus.FILLED
        and done.avg_fill_price == D("1.0851")
        and done.filled_quantity == 10_000
    )
    fills = await adapter.executions_since(NOW - timedelta(days=30))
    assert (
        len(fills) == 1
        and fills[0].fill_id == "9000"
        and fills[0].quantity == 10_000
        and fills[0].price == D("1.0851")
    )
    assert fills[0].client_order_id == req.client_order_id
    assert [(p.instrument.key, p.quantity, p.avg_price) for p in await adapter.positions()] == [
        ("FOREX:EURUSD", D(10_000), D("1.0851"))
    ]
    await adapter.place_order(
        await request(adapter, side=Side.SELL, limit_price=D("1.08"))
    )  # closes it on a netted account
    assert await adapter.positions() == []
    assert conn.positions == {}


async def test_partial_fill_and_modify_cancel() -> None:
    adapter, conn = await make()
    req = await request(adapter, quantity=D(20_000))
    ack = await adapter.place_order(req)
    conn.fill(int(ack.broker_order_id or "0"), D(500_000), D("1.0800"))
    part = await adapter.order_status(req.client_order_id)
    assert (
        part is not None
        and part.filled_quantity == 5_000
        and part.status is OrderStatus.PARTIALLY_FILLED
    )
    await adapter.modify_order(ack.broker_order_id or "", OrderChanges(limit_price=D("1.0790")))
    changed = await adapter.order_status(req.client_order_id)
    assert changed is not None and changed.limit_price == D("1.079")
    await adapter.cancel_order(ack.broker_order_id or "")
    done = await adapter.order_status(req.client_order_id)
    assert done is not None and done.status is OrderStatus.CANCELLED
    with pytest.raises(OrderRejectedError):
        await adapter.cancel_order(ack.broker_order_id or "")


def test_status_and_error_mapping() -> None:
    assert (
        status_for(2, D(1)) is OrderStatus.FILLED and status_for(5, D(0)) is OrderStatus.CANCELLED
    )
    assert (
        status_for(4, D(0)) is OrderStatus.CANCELLED and status_for(3, D(0)) is OrderStatus.REJECTED
    )
    assert (
        status_for(1, D(0)) is OrderStatus.ACKNOWLEDGED
        and status_for(1, D(2)) is OrderStatus.PARTIALLY_FILLED
    )
    assert (
        status_for(None, D(0)) is OrderStatus.UNKNOWN
        and status_for(99, D(0)) is OrderStatus.UNKNOWN
    )
    assert isinstance(map_error("CH_ACCESS_TOKEN_INVALID", ""), AuthError)
    assert isinstance(map_error("REQUEST_FREQUENCY_EXCEEDED", "", 2), RateLimitError)
    assert isinstance(map_error("MARKET_CLOSED", "closed"), OrderRejectedError)


async def test_account_quotes_stream_and_history() -> None:
    adapter, conn = await make(account_currency="EUR")
    s = await adapter.account_summary()
    assert (
        s.equity.amount == D("100000.50")
        and s.equity.currency == "EUR"
        and s.account_id == str(CTID)
    )
    inst = next(i for i in await adapter.instrument_master() if i.key == "FOREX:EURUSD").instrument
    stream = adapter.stream_quotes([inst])
    conn.push_spot(
        EURUSD, D("1.08500"), None
    )  # a one-sided update is held until both sides are known
    conn.push_spot(EURUSD, None, D("1.08512"))
    q = await asyncio.wait_for(anext(stream), 2)
    assert q.bid == D("1.08500") and q.ask == D("1.08512") and q.instrument_key == "FOREX:EURUSD"
    await stream.aclose()
    bars = await adapter.history(inst, Timeframe.D1, datetime(2025, 1, 1, tzinfo=UTC), NOW)
    assert bars and all(b.low <= b.open <= b.high and b.low <= b.close <= b.high for b in bars)
    assert bars[0].low == D("1.08000") and bars[0].high == D("1.08050")
    with pytest.raises(AdapterError):
        await adapter.history(
            inst, Timeframe.H4 if False else Timeframe.MN1, datetime(2025, 1, 1, tzinfo=UTC), NOW
        )


async def test_disconnect_blocks_calls_and_reconnect_works() -> None:
    adapter, conn = await make()
    req = await request(adapter)
    await adapter.place_order(req)
    await adapter.disconnect()
    assert not conn.connected
    with pytest.raises(TransientError):
        await adapter.account_summary()
    await adapter.connect()
    assert (await adapter.health()).ok
    assert await adapter.order_status(req.client_order_id) is not None


# ---------------------------------------------------------------------- the real transport, over a local socket
async def _serve(handler: Any) -> tuple[Any, str]:
    server = await websockets.serve(handler, "127.0.0.1", 0)
    port = next(iter(server.sockets)).getsockname()[1]
    return server, f"ws://127.0.0.1:{port}"


async def test_websocket_connection_correlates_replies_and_delivers_events() -> None:
    async def handler(ws: Any) -> None:
        async for raw in ws:
            msg = json.loads(raw)
            if msg["payloadType"] == 51:
                continue
            await ws.send(
                json.dumps(
                    {"payloadType": 2126, "payload": {"executionType": 2, "note": "event first"}}
                )
            )  # unsolicited
            await ws.send(
                json.dumps(
                    {
                        "clientMsgId": msg["clientMsgId"],
                        "payloadType": msg["payloadType"] + 1,
                        "payload": {"echo": msg["payload"]},
                    }
                )
            )

    server, url = await _serve(handler)
    conn = WebSocketJsonConnection(url, request_timeout=2.0, heartbeat_seconds=0.05)
    await conn.connect()
    try:
        ptype, payload = await conn.request(2100, {"clientId": "x"})
        assert ptype == 2101 and payload == {"echo": {"clientId": "x"}}
        event = await asyncio.wait_for(anext(conn.events()), 2)
        assert event == (2126, {"executionType": 2, "note": "event first"})
    finally:
        await conn.close()
        server.close()
        await server.wait_closed()
    assert not conn.connected
    with pytest.raises(TransientError):
        await conn.request(2100, {})


async def test_websocket_connection_timeouts_are_ambiguous_only_for_mutating_requests() -> None:
    async def silent(ws: Any) -> None:
        async for _ in ws:
            pass

    server, url = await _serve(silent)
    conn = WebSocketJsonConnection(url, request_timeout=0.2, heartbeat_seconds=10)
    await conn.connect()
    try:
        with pytest.raises(TransientError):
            await conn.request(2121, {})
        with pytest.raises(AmbiguousError):
            await conn.request(2106, {}, mutating=True)
    finally:
        await conn.close()
        server.close()
        await server.wait_closed()


async def test_websocket_connection_drop_fails_pending_requests_as_ambiguous_and_unreachable_host_is_transient() -> (
    None
):
    async def hang_up(ws: Any) -> None:
        await ws.recv()
        await ws.close()

    server, url = await _serve(hang_up)
    conn = WebSocketJsonConnection(url, request_timeout=2.0)
    await conn.connect()
    try:
        with pytest.raises(AmbiguousError):
            await conn.request(2106, {}, mutating=True)
    finally:
        await conn.close()
        server.close()
        await server.wait_closed()
    with pytest.raises(TransientError):
        await WebSocketJsonConnection("ws://127.0.0.1:1", request_timeout=0.5).connect()
