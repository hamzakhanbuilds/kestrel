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
    TransientError,
)
from bot.brokers.fyers import FyersAdapter
from bot.brokers.fyers.adapter import status_for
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
from tests.brokers.fakes.fyers import APP_ID, RELIANCE, TOKEN, FakeFyers, err

NOW = datetime(2026, 10, 1, 14, 0, tzinfo=UTC)  # 19:30 IST
FAST = RateLimiter({"default": RateSpec(D(10_000), 10_000), "orders": RateSpec(D(10_000), 10_000)})


def build(fake: FakeFyers, token: str = TOKEN, issued: datetime | None = None) -> FyersAdapter:
    return FyersAdapter(
        APP_ID,
        Secret(token),
        token_issued_at=issued or NOW - timedelta(hours=1),
        transport=fake.transport,
        clock=FixedClock(NOW),
        limiter=FAST,
        poll_seconds=0.001,
    )


async def make(token: str = TOKEN) -> tuple[FyersAdapter, FakeFyers]:
    fake = FakeFyers()
    adapter = build(fake, token)
    await adapter.connect()
    return adapter, fake


async def request(adapter: FyersAdapter, **over: Any) -> OrderRequest:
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


async def test_symbol_master_from_csv() -> None:
    adapter, _ = await make()
    specs = {s.key: s for s in await adapter.instrument_master()}
    assert set(specs) == {
        "XNSE:RELIANCE",
        "XNSE:TCS",
        "XNSE:NIFTY26OCTFUT",
        "XNSE:NIFTY26OCT25000CE",
    }  # BE series, zero lot and index skipped
    rel = specs["XNSE:RELIANCE"]
    assert rel.tokens["fyers"] == RELIANCE and rel.lot_size == 1
    assert rel.tick_table is not None and rel.tick_table.tick_for(D(2500)) == D("0.05")
    fut = specs["XNSE:NIFTY26OCTFUT"]
    assert fut.instrument.asset_class is AssetClass.FUTURE and fut.lot_size == 75
    assert fut.instrument.expiry is not None and fut.instrument.expiry.isoformat() == "2026-10-27"
    opt = specs["XNSE:NIFTY26OCT25000CE"]
    assert opt.instrument.strike == D(25000) and opt.instrument.asset_class is AssetClass.OPTION


async def test_master_failure_is_transient() -> None:
    fake = FakeFyers()
    fake.master_status = 503
    adapter = build(fake)
    with pytest.raises(TransientError):
        await adapter.connect()
    await adapter.aclose()


async def test_token_expiry_and_bad_token() -> None:
    adapter, _ = await make()
    assert (await adapter.health()).session_expires_at == adapter.session_expires_at
    stale = build(FakeFyers(), issued=NOW - timedelta(days=2))
    with pytest.raises(AuthError, match="expired"):
        await stale.connect()
    await stale.aclose()
    with pytest.raises(AuthError):
        await make(token="wrong")


async def test_place_order_fields_and_tag_round_trip() -> None:
    adapter, fake = await make()
    req = await request(adapter, limit_price=D("2000.05"))
    ack = await adapter.place_order(req)
    sent = fake.orders[ack.broker_order_id or ""]["_bag"]
    assert sent["orderTag"] == adapter.client_ref(req.client_order_id)
    assert sent["symbol"] == RELIANCE and sent["productType"] == "CNC" and sent["type"] == 1
    assert (
        sent["side"] == 1
        and sent["limitPrice"] == 2000.05
        and sent["qty"] == 10
        and sent["validity"] == "DAY"
    )
    found = await adapter.order_status(req.client_order_id)  # echoed tag has a "1:" prefix
    assert found is not None and found.client_ref == adapter.client_ref(req.client_order_id)
    assert found.status is OrderStatus.ACKNOWLEDGED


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
    assert bag["type"] == 3 and bag["side"] == -1 and bag["stopPrice"] == 2400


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
    assert not [c for c in fake.calls if c == ("POST", "/api/v3/orders/sync")]


async def test_duplicate_guard_ambiguity_and_rejection() -> None:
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
    fake.fail_next, fake.fail_only = [err("Invalid symbol", -50)], "POST"
    with pytest.raises(OrderRejectedError) as bad:
        await adapter.place_order(await request(adapter, limit_price=D("1980")))
    assert bad.value.code == "-50"
    fake.fail_next = [httpx.Response(200, json={"s": "error", "message": "Something broke"})]
    with pytest.raises(AmbiguousError):
        await adapter.place_order(await request(adapter, limit_price=D("1970")))


async def test_marketable_order_fills_with_trade_number_and_position() -> None:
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
    assert len(fills) == 1 and fills[0].fill_id.startswith("T")
    assert fills[0].client_order_id == adapter.client_ref(req.client_order_id)
    assert fills[0].quantity == 10 and fills[0].price == D("2500.0")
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


def test_status_codes() -> None:
    assert (
        status_for(2, D(10)) is OrderStatus.FILLED and status_for(1, D(0)) is OrderStatus.CANCELLED
    )
    assert (
        status_for(5, D(0)) is OrderStatus.REJECTED
        and status_for(4, D(0)) is OrderStatus.SUBMITTING
    )
    assert status_for(6, D(0)) is OrderStatus.ACKNOWLEDGED
    assert status_for(6, D(3)) is OrderStatus.PARTIALLY_FILLED
    assert (
        status_for(99, D(0)) is OrderStatus.UNKNOWN
        and status_for(None, D(0)) is OrderStatus.UNKNOWN
    )


async def test_account_quotes_history() -> None:
    adapter, _ = await make()
    s = await adapter.account_summary()
    assert s.equity.amount == D("100000.75") and s.margin_used.amount == D("10000.25")
    assert s.margin_available.amount == D("90000.5") and s.equity.currency == "INR"
    inst = next(i for i in await adapter.instrument_master() if i.key == "XNSE:RELIANCE").instrument
    q = await anext(adapter.stream_quotes([inst]))
    assert q.bid == D("2499.9") and q.ask == D("2500.0")
    bars = await adapter.history(inst, Timeframe.D1, datetime(2026, 9, 1, tzinfo=UTC), NOW)
    assert len(bars) == 4 and all(b.low <= b.close <= b.high for b in bars)
    with pytest.raises(AdapterError):
        await adapter.history(inst, Timeframe.H4, datetime(2026, 9, 1, tzinfo=UTC), NOW)


async def test_calls_before_connect_are_not_sent() -> None:
    fake = FakeFyers()
    adapter = build(fake)
    with pytest.raises(TransientError):
        await adapter.positions()
    assert fake.calls == []
    await adapter.aclose()
