from __future__ import annotations

import json
from collections import namedtuple
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from bot.brokers.base import (
    AdapterError,
    AmbiguousError,
    AuthError,
    NotSupportedError,
    OrderChanges,
    OrderRejectedError,
    RateLimitError,
    TransientError,
)
from bot.brokers.mt5 import Mt5Adapter, Mt5HttpBridge
from bot.brokers.mt5 import adapter as a
from bot.brokers.mt5.adapter import status_for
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
from tests.brokers.fakes.mt5 import MAGIC, FakeMt5Bridge
from tools.mt5_bridge import authorized, dispatch, make_handler

NOW = datetime(2026, 9, 21, 14, 0, tzinfo=UTC)


def build(bridge: FakeMt5Bridge, **over: Any) -> Mt5Adapter:
    kw: dict[str, Any] = {
        "magic": MAGIC,
        "symbols": {"EURUSD": "EURUSD", "GBPUSD": "GBPUSD"},
        "clock": FixedClock(NOW),
        "poll_seconds": 0.001,
    }
    kw.update(over)
    return Mt5Adapter(bridge, **kw)


async def make(**over: Any) -> tuple[Mt5Adapter, FakeMt5Bridge]:
    bridge = FakeMt5Bridge()
    adapter = build(bridge, **over)
    await adapter.connect()
    return adapter, bridge


async def request(adapter: Mt5Adapter, **over: Any) -> OrderRequest:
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


def sent(bridge: FakeMt5Bridge) -> list[dict[str, Any]]:
    return [args["request"] for m, args in bridge.calls if m == "order_send"]


async def test_instrument_master_in_units_and_discovery_of_fx_names() -> None:
    adapter, _ = await make()
    specs = {s.key: s for s in await adapter.instrument_master()}
    assert set(specs) == {"FOREX:EURUSD", "FOREX:GBPUSD"}
    eur = specs["FOREX:EURUSD"]
    assert eur.instrument.asset_class is AssetClass.FX and eur.instrument.currency == "USD"
    assert (
        eur.lot_size == 1000 and eur.min_quantity == 1000 and eur.freeze_quantity == D(10_000_000)
    )  # 0.01 lot = 1,000 units
    assert eur.tick_table is not None and eur.tick_table.tick_for(D("1.085")) == D("0.00001")
    discovered = build(FakeMt5Bridge(), symbols=None)
    await discovered.connect()
    assert {s.key for s in await discovered.instrument_master()} == {
        "FOREX:EURUSD",
        "FOREX:GBPUSD",
    }  # XAUUSD/US500/EURUSD.m are not 6-letter FX


async def test_broker_symbol_suffixes_are_mapped() -> None:
    adapter, bridge = await make(symbols={"EURUSD": "EURUSD.m"})
    req = await request(adapter, limit_price=D("1.07"))
    await adapter.place_order(req)
    assert sent(bridge)[0]["symbol"] == "EURUSD.m"
    assert [s.key for s in await adapter.instrument_master()] == ["FOREX:EURUSD"]


async def test_hedging_unknown_mode_and_disabled_trading_are_refused() -> None:
    with pytest.raises(AuthError, match="HEDGING"):
        await build(FakeMt5Bridge(margin_mode=2)).connect()
    with pytest.raises(AuthError, match="not allowed"):
        await build(FakeMt5Bridge(trade_allowed=False)).connect()

    class Silent(FakeMt5Bridge):
        async def call(self, method: str, **args: Any) -> Any:
            res = await super().call(method, **args)
            if method == "account_info":
                res = {k: v for k, v in res.items() if k != "margin_mode"}
            return res

    with pytest.raises(AuthError, match="netting_confirmed"):
        await build(Silent()).connect()
    await build(Silent(), netting_confirmed=True).connect()


async def test_health_reflects_the_terminal() -> None:
    adapter, bridge = await make()
    assert (await adapter.health()).ok
    bridge.connected = False
    assert not (await adapter.health()).ok
    with pytest.raises(TransientError):
        await adapter.account_summary()


async def test_passive_limit_is_a_pending_order_with_comment_and_magic() -> None:
    adapter, bridge = await make()
    req = await request(adapter, limit_price=D("1.07500"))
    ack = await adapter.place_order(req)
    r = sent(bridge)[0]
    assert (
        r["action"] == a.ACTION_PENDING
        and r["type"] == a.T_BUY_LIMIT
        and r["symbol"] == "EURUSD"
        and r["volume"] == "0.1"
    )
    assert (
        r["price"] == "1.07500"
        and r["magic"] == MAGIC
        and r["comment"] == req.client_order_id
        and r["type_time"] == a.TIME_GTC
    )
    assert ack.status is OrderStatus.ACKNOWLEDGED
    found = await adapter.order_status(req.client_order_id)
    assert (
        found is not None
        and found.status is OrderStatus.ACKNOWLEDGED
        and found.quantity == 10_000
        and found.limit_price == D("1.075")
    )
    assert found.client_ref == req.client_order_id and found.order_type is OrderType.LIMIT
    assert await adapter.order_status(new_client_order_id(Mode.PAPER)) is None


async def test_marketable_limit_becomes_a_deal_that_cannot_slip_past_the_limit() -> None:
    adapter, bridge = await make()
    req = await request(adapter, limit_price=D("1.08530"))  # ask is 1.08510: 20 points of room
    ack = await adapter.place_order(req)
    r = sent(bridge)[0]
    assert (
        r["action"] == a.ACTION_DEAL
        and r["type"] == a.T_BUY
        and r["price"] == "1.08510"
        and r["deviation"] == 20
    )
    assert r["type_filling"] == a.FILL_IOC and ack.status is OrderStatus.FILLED
    sell = await request(adapter, side=Side.SELL, limit_price=D("1.08490"))
    await adapter.place_order(sell)
    r2 = sent(bridge)[1]
    assert r2["type"] == a.T_SELL and r2["price"] == "1.08500" and r2["deviation"] == 10


async def test_market_order_uses_the_configured_deviation_and_a_supported_filling_mode() -> None:
    adapter, bridge = await make(deviation_points=15)
    req = await request(
        adapter, order_type=OrderType.MARKET, limit_price=None, time_in_force=TimeInForce.FOK
    )
    await adapter.place_order(req)
    r = sent(bridge)[0]
    assert r["deviation"] == 15 and r["type_filling"] == a.FILL_FOK and r["price"] == "1.08510"
    assert adapter._filling({"filling_mode": 0}, TimeInForce.IOC) == a.FILL_RETURN  # noqa: SLF001
    assert adapter._filling({"filling_mode": 1}, TimeInForce.IOC) == a.FILL_FOK  # noqa: SLF001


async def test_stop_and_stop_limit_order_codes() -> None:
    adapter, bridge = await make()
    await adapter.place_order(
        await request(
            adapter,
            order_type=OrderType.STOP,
            side=Side.SELL,
            limit_price=None,
            stop_price=D("1.07"),
        )
    )
    assert sent(bridge)[0]["type"] == a.T_SELL_STOP and sent(bridge)[0]["price"] == "1.07000"
    bridge.symbols["EURUSD"]["name"] = "EURUSD"
    await adapter.place_order(
        await request(
            adapter,
            order_type=OrderType.STOP_LIMIT,
            side=Side.BUY,
            limit_price=D("1.1010"),
            stop_price=D("1.1000"),
        )
    )
    r = sent(bridge)[1]
    assert (
        r["type"] == a.T_BUY_STOP_LIMIT and r["price"] == "1.10000" and r["stoplimit"] == "1.10100"
    )


async def test_unsupported_shapes_are_refused_before_any_call() -> None:
    adapter, bridge = await make()
    for r in [
        await request(adapter, time_in_force=TimeInForce.IOC),  # pending orders: GTC/DAY only
        await request(adapter, quantity=D(10_500)),
        await request(
            adapter, order_type=OrderType.TRAILING_STOP, limit_price=None, trail_amount=D("0.001")
        ),
    ]:
        with pytest.raises(OrderRejectedError):
            await adapter.place_order(r)
    assert sent(bridge) == []


async def test_retcodes_map_to_the_error_taxonomy() -> None:
    adapter, bridge = await make()
    cases: list[tuple[int, type[Exception]]] = [
        (10006, OrderRejectedError),
        (10019, OrderRejectedError),
        (10012, AmbiguousError),
        (10031, TransientError),
        (10024, RateLimitError),
    ]
    for code, exc in cases:
        bridge.script = [{"retcode": code, "comment": f"code {code}"}]
        with pytest.raises(exc):
            await adapter.place_order(
                await request(adapter, limit_price=D("1.0700") - D(code) / D(10_000_000))
            )
    bridge.script = [{"retcode": 10019, "comment": "No money"}]
    with pytest.raises(OrderRejectedError) as nm:
        await adapter.place_order(await request(adapter, limit_price=D("1.0690")))
    assert nm.value.code == "10019"
    bridge.script = [
        {"retcode": 10009, "comment": "done"}
    ]  # success without any ticket cannot be tracked
    with pytest.raises(AmbiguousError):
        await adapter.place_order(await request(adapter, limit_price=D("1.0680")))


async def test_duplicate_guard_and_lost_reply_resolved_by_comment() -> None:
    adapter, bridge = await make()
    req = await request(adapter, limit_price=D("1.07"))
    await adapter.place_order(req)
    with pytest.raises(OrderRejectedError) as dup:
        await adapter.place_order(req)
    assert dup.value.code == "DUPLICATE" and len(bridge.orders) == 1
    bridge.drop_reply_after_apply = True
    lost = await request(adapter, limit_price=D("1.069"))
    with pytest.raises(AmbiguousError):
        await adapter.place_order(lost)
    assert await adapter.order_status(lost.client_order_id) is not None and len(bridge.orders) == 2
    bridge.drop_reply_after_apply = True
    filled = await request(
        adapter, limit_price=D("1.0860")
    )  # marketable: a deal whose reply is lost
    with pytest.raises(AmbiguousError):
        await adapter.place_order(filled)
    done = await adapter.order_status(filled.client_order_id)  # found in the order history
    assert done is not None and done.status is OrderStatus.FILLED and done.filled_quantity == 10_000


async def test_fills_positions_and_other_robots_are_ignored() -> None:
    adapter, bridge = await make()
    req = await request(adapter, limit_price=D("1.0860"))
    await adapter.place_order(req)
    fills = await adapter.executions_since(NOW - timedelta(days=1))
    assert (
        len(fills) == 1
        and fills[0].fill_id == "9000"
        and fills[0].quantity == 10_000
        and fills[0].price == D("1.0851")
    )
    assert fills[0].client_order_id == req.client_order_id and fills[0].side is Side.BUY
    assert [(p.instrument.key, p.quantity, p.avg_price) for p in await adapter.positions()] == [
        ("FOREX:EURUSD", D(10_000), D("1.0851"))
    ]
    await adapter.place_order(await request(adapter, side=Side.SELL, limit_price=D("1.0840")))
    assert await adapter.positions() == []
    bridge.deals.append({**bridge.deals[0], "ticket": 1, "magic": 1, "comment": "other robot"})
    assert (
        len(await adapter.executions_since(NOW - timedelta(days=1))) == 2
    )  # ours only: buy and sell
    bridge.orders[9999] = {
        **next(iter(bridge.orders.values())),
        "ticket": 9999,
        "magic": 1,
        "state": a.ST_PLACED,
        "comment": "x",
    }
    assert 9999 not in [int(o.broker_order_id or 0) for o in await adapter.open_orders()]


async def test_partial_fill_modify_and_cancel() -> None:
    adapter, bridge = await make()
    req = await request(adapter, limit_price=D("1.0700"), quantity=D(20_000))
    ack = await adapter.place_order(req)
    ticket = int(ack.broker_order_id or "0")
    bridge.fill_pending(ticket, D("0.05"))
    part = await adapter.order_status(req.client_order_id)
    assert (
        part is not None
        and part.status is OrderStatus.PARTIALLY_FILLED
        and part.filled_quantity == 5_000
    )
    await adapter.modify_order(ack.broker_order_id or "", OrderChanges(limit_price=D("1.0710")))
    changed = await adapter.order_status(req.client_order_id)
    assert changed is not None and changed.limit_price == D("1.071")
    with pytest.raises(NotSupportedError):
        await adapter.modify_order(ack.broker_order_id or "", OrderChanges(quantity=D(30_000)))
    await adapter.cancel_order(ack.broker_order_id or "")
    done = await adapter.order_status(req.client_order_id)
    assert done is not None and done.status is OrderStatus.CANCELLED
    with pytest.raises(OrderRejectedError):
        await adapter.cancel_order(ack.broker_order_id or "")


def test_status_vocabulary() -> None:
    assert (
        status_for(a.ST_FILLED, D(1)) is OrderStatus.FILLED
        and status_for(a.ST_CANCELED, D(0)) is OrderStatus.CANCELLED
    )
    assert (
        status_for(a.ST_EXPIRED, D(0)) is OrderStatus.CANCELLED
        and status_for(a.ST_REJECTED, D(0)) is OrderStatus.REJECTED
    )
    assert (
        status_for(a.ST_PLACED, D(0)) is OrderStatus.ACKNOWLEDGED
        and status_for(a.ST_PARTIAL, D(1)) is OrderStatus.PARTIALLY_FILLED
    )
    assert status_for(a.ST_STARTED, D(0)) is OrderStatus.SUBMITTING
    assert (
        status_for(8, D(0)) is OrderStatus.UNKNOWN and status_for(None, D(0)) is OrderStatus.UNKNOWN
    )


async def test_account_quotes_and_history() -> None:
    adapter, _ = await make()
    s = await adapter.account_summary()
    assert (
        s.equity.amount == D("10050.25")
        and s.cash.amount == D("10000.5")
        and s.margin_used.amount == D("100.25")
    )
    assert s.margin_available.amount == D("9950.0") and s.account_id == "5001"
    inst = (await adapter.instrument_master())[0].instrument
    q = await anext(adapter.stream_quotes([inst]))
    assert q.bid == D("1.085") and q.ask == D("1.0851")
    bars = await adapter.history(inst, Timeframe.D1, datetime(2020, 1, 1, tzinfo=UTC), NOW)
    assert bars and all(b.low <= b.close <= b.high for b in bars)
    with pytest.raises(AdapterError):
        await adapter.history(inst, Timeframe.MN1, datetime(2020, 1, 1, tzinfo=UTC), NOW)


async def test_aclose_closes_the_bridge() -> None:
    adapter, bridge = await make()
    await adapter.aclose()
    assert bridge.closed
    with pytest.raises(TransientError):
        await adapter.positions()


# ---------------------------------------------------------------------- the reference bridge and its HTTP client
Info = namedtuple("Info", "login currency balance")
Result = namedtuple("Result", "retcode order deal comment request")


def fake_package(**over: Any) -> SimpleNamespace:
    calls: list[tuple[str, Any]] = []

    def order_send(req: dict[str, Any]) -> Result:
        calls.append(("order_send", req))
        return Result(10009, 11, 22, "done", req)

    ns = SimpleNamespace(
        calls=calls,
        account_info=lambda: Info(5001, "USD", 1000.5),
        orders_get=lambda: None,
        positions_get=lambda: (),
        order_send=order_send,
        history_deals_get=lambda start, end: calls.append(("deals", (start, end))) or (),
        copy_rates_range=lambda sym, tf, start, end: [],
        last_error=lambda: (1, "Success"),
    )
    for k, v in over.items():
        setattr(ns, k, v)
    return ns


def test_bridge_dispatch_whitelist_conversions_and_errors() -> None:
    mt5 = fake_package()
    assert dispatch(mt5, "account_info", {}) == {
        "ok": True,
        "result": {"login": 5001, "currency": "USD", "balance": 1000.5},
    }
    assert dispatch(mt5, "os_system", {"cmd": "x"})["ok"] is False  # not whitelisted
    res = dispatch(
        mt5,
        "order_send",
        {"request": {"symbol": "EURUSD", "volume": "0.10", "price": "1.08510", "comment": "c"}},
    )
    assert res == {
        "ok": True,
        "result": {"retcode": 10009, "order": 11, "deal": 22, "comment": "done"},
    }  # request echo dropped
    assert (
        mt5.calls[0][1]["volume"] == 0.1 and mt5.calls[0][1]["price"] == 1.0851
    )  # numeric strings become floats
    assert dispatch(mt5, "orders_get", {}) == {
        "ok": True,
        "result": [],
    }  # None + "no error" = empty
    dispatch(mt5, "history_deals_get", {"date_from": 1_790_000_000, "date_to": 1_790_003_600})
    assert mt5.calls[1][1][0] == datetime.fromtimestamp(1_790_000_000, UTC)
    broken = fake_package(
        order_send=lambda req: None, last_error=lambda: (-10004, "No IPC connection")
    )
    assert dispatch(broken, "order_send", {"request": {}})["kind"] == "not_connected"
    boom = fake_package(account_info=lambda: (_ for _ in ()).throw(ValueError("bad")))
    assert dispatch(boom, "account_info", {})["error"].startswith("ValueError")


def test_bridge_authorisation_is_constant_time_and_required() -> None:
    assert authorized("Bearer s3cret", "s3cret") and not authorized("Bearer nope", "s3cret")
    assert not authorized(None, "s3cret") and not authorized("Bearer ", "")


def http_bridge(mt5: SimpleNamespace, token: str = "s3cret") -> Mt5HttpBridge:
    def handle(request: httpx.Request) -> httpx.Response:
        if not authorized(request.headers.get("Authorization"), "s3cret"):
            return httpx.Response(401, json={"ok": False, "error": "unauthorized"})
        msg = json.loads(request.content)
        return httpx.Response(200, json=dispatch(mt5, msg["method"], msg["args"]))

    return Mt5HttpBridge(
        "http://127.0.0.1:8765", Secret(token), transport=httpx.MockTransport(handle)
    )


async def test_http_bridge_client_round_trip_errors_and_remote_guard() -> None:
    bridge = http_bridge(fake_package())
    assert await bridge.call("account_info") == {
        "login": 5001,
        "currency": "USD",
        "balance": D("1000.5"),
    }  # decimals, never floats
    assert (await bridge.call("order_send", request={"symbol": "EURUSD", "volume": "0.1"}))[
        "retcode"
    ] == 10009
    with pytest.raises(AdapterError):
        await bridge.call("shutdown")
    with pytest.raises(AuthError):
        await http_bridge(fake_package(), token="wrong").call("account_info")
    down = http_bridge(
        fake_package(order_send=lambda r: None, last_error=lambda: (-10004, "No IPC"))
    )
    with pytest.raises(TransientError):
        await down.call("order_send", request={})
    with pytest.raises(AdapterError, match="not on this machine"):
        Mt5HttpBridge("http://10.0.0.5:8765", Secret("x"))
    Mt5HttpBridge("http://10.0.0.5:8765", Secret("x"), allow_remote=True)
    assert make_handler(fake_package(), "t") is not None
