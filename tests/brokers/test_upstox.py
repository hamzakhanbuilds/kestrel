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
from bot.brokers.ratelimit import RateLimiter, RateSpec
from bot.brokers.upstox import UpstoxAdapter
from bot.brokers.upstox.adapter import status_for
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
from tests.brokers.fakes.upstox import RELIANCE, TOKEN, FakeUpstox

NOW = datetime(2026, 10, 1, 14, 0, tzinfo=UTC)  # 19:30 IST
FAST = RateLimiter({"default": RateSpec(D(10_000), 10_000), "orders": RateSpec(D(10_000), 10_000)})


async def make(
    token: str = TOKEN, issued: datetime | None = None
) -> tuple[UpstoxAdapter, FakeUpstox]:
    fake = FakeUpstox()
    adapter = UpstoxAdapter(
        Secret(token),
        token_issued_at=issued or NOW - timedelta(hours=1),
        transport=fake.transport,
        clock=FixedClock(NOW),
        limiter=FAST,
        poll_seconds=0.001,
    )
    await adapter.connect()
    return adapter, fake


async def request(adapter: UpstoxAdapter, **over: Any) -> OrderRequest:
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


async def test_instrument_master_from_the_gzipped_json() -> None:
    adapter, _ = await make()
    specs = {s.key: s for s in await adapter.instrument_master()}
    assert set(specs) == {
        "XNSE:RELIANCE",
        "XNSE:TCS",
        "XNSE:NIFTY FUT 27 OCT 26",
        "XNSE:NIFTY 25000 CE 27 OCT 26",
    }  # index/bad lot skipped
    rel = specs["XNSE:RELIANCE"]
    assert (
        rel.tokens["upstox"] == "NSE_EQ|INE002A01018"
        and rel.lot_size == 1
        and rel.freeze_quantity == 100000
    )
    assert rel.tick_table is not None and rel.tick_table.tick_for(D(2500)) == D(
        "0.05"
    )  # file gives paise
    fut = specs["XNSE:NIFTY FUT 27 OCT 26"]
    assert (
        fut.instrument.asset_class is AssetClass.FUTURE
        and fut.lot_size == 75
        and fut.instrument.expiry is not None
    )
    assert fut.instrument.expiry.isoformat() == "2026-10-27" and fut.freeze_quantity == 1800
    opt = specs["XNSE:NIFTY 25000 CE 27 OCT 26"]
    assert opt.instrument.strike == D(25000) and opt.instrument.asset_class is AssetClass.OPTION


async def test_instrument_file_failure_is_transient() -> None:
    fake = FakeUpstox()
    fake.assets_status = 503
    adapter = UpstoxAdapter(
        Secret(TOKEN),
        token_issued_at=NOW - timedelta(hours=1),
        transport=fake.transport,
        clock=FixedClock(NOW),
        limiter=FAST,
    )
    with pytest.raises(TransientError):
        await adapter.connect()
    await adapter.aclose()


async def test_token_expiry_is_0330_ist_and_an_expired_token_cannot_connect() -> None:
    adapter, _ = await make()
    assert adapter.session_expires_at == datetime(
        2026, 10, 1, 22, 0, tzinfo=UTC
    )  # 03:30 IST next day
    health = await adapter.health()
    assert health.ok and health.session_expires_at == adapter.session_expires_at
    stale = UpstoxAdapter(
        Secret(TOKEN),
        token_issued_at=NOW - timedelta(days=2),
        transport=FakeUpstox().transport,
        clock=FixedClock(NOW),
    )
    with pytest.raises(AuthError, match="expired"):
        await stale.connect()
    await stale.aclose()


async def test_bad_token_is_an_auth_error() -> None:
    with pytest.raises(AuthError):
        await make(token="wrong")


async def test_place_order_uses_the_hft_host_and_documented_fields() -> None:
    adapter, fake = await make()
    req = await request(adapter, limit_price=D("2000.05"))
    ack = await adapter.place_order(req)
    assert ack.broker_order_id
    host, _, path = next(c for c in fake.calls if c[2] == "/v2/order/place")
    assert host == "api-hft.upstox.com" and path == "/v2/order/place"
    sent = fake.orders[ack.broker_order_id]["_bag"]
    assert (
        sent["tag"] == req.client_order_id
        and sent["instrument_token"] == RELIANCE
        and sent["product"] == "D"
    )
    assert (
        sent["order_type"] == "LIMIT"
        and sent["validity"] == "DAY"
        and sent["transaction_type"] == "BUY"
    )
    assert sent["price"] == 2000.05 and sent["quantity"] == 10 and sent["disclosed_quantity"] == 0
    found = await adapter.order_status(req.client_order_id)
    assert (
        found is not None
        and found.client_ref == req.client_order_id
        and found.status is OrderStatus.ACKNOWLEDGED
    )


async def test_products_order_types_and_market_protection() -> None:
    adapter, fake = await make()
    mis = await adapter.place_order(
        await request(adapter, product=ProductType.MIS, limit_price=D("1999"))
    )
    assert fake.orders[mis.broker_order_id or ""]["_bag"]["product"] == "I"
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
    assert bag["order_type"] == "SL-M" and bag["trigger_price"] == 2400 and bag["validity"] == "IOC"
    mkt = await adapter.place_order(
        await request(adapter, order_type=OrderType.MARKET, limit_price=None)
    )
    assert fake.orders[mkt.broker_order_id or ""]["_bag"]["market_protection"] == -1


async def test_unsupported_shapes_refused_before_any_order_call() -> None:
    adapter, fake = await make()
    reqs = [
        await request(adapter, time_in_force=TimeInForce.GTC),
        await request(
            adapter, order_type=OrderType.TRAILING_STOP, limit_price=None, trail_amount=D(5)
        ),
    ]
    before = len([c for c in fake.calls if c[2] == "/v2/order/place"])
    for r in reqs:
        with pytest.raises(OrderRejectedError):
            await adapter.place_order(r)
    assert len([c for c in fake.calls if c[2] == "/v2/order/place"]) == before


async def test_duplicate_guard_ambiguous_send_and_rejection_codes() -> None:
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
        [
            httpx.Response(
                400,
                json={
                    "status": "error",
                    "errors": [{"errorCode": "UDAPI1021", "message": "Invalid instrument"}],
                },
            )
        ],
        "POST",
    )
    with pytest.raises(OrderRejectedError) as bad:
        await adapter.place_order(await request(adapter, limit_price=D("1980")))
    assert bad.value.code == "UDAPI1021"


async def test_marketable_order_fills_with_a_real_trade_id_and_position() -> None:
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
        and fills[0].fill_id.startswith("T")
        and fills[0].client_order_id == req.client_order_id
    )
    assert fills[0].quantity == 10 and fills[0].price == D("2500.00")
    assert [(p.instrument.key, p.quantity) for p in await adapter.positions()] == [
        ("XNSE:RELIANCE", D(10))
    ]
    assert fake.positions[RELIANCE]["qty"] == 10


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
    assert (
        status_for("open", D(0)) is OrderStatus.ACKNOWLEDGED
        and status_for("open", D(4)) is OrderStatus.PARTIALLY_FILLED
    )
    assert status_for("trigger pending", D(0)) is OrderStatus.ACKNOWLEDGED
    assert status_for("put order req received", D(0)) is OrderStatus.SUBMITTING
    assert status_for("cancelled after market order", D(0)) is OrderStatus.CANCELLED
    assert status_for("rejected", D(0)) is OrderStatus.REJECTED
    assert (
        status_for("something new", D(0)) is OrderStatus.UNKNOWN
    )  # forces a status query, never a guess


async def test_account_quotes_history() -> None:
    adapter, _ = await make()
    s = await adapter.account_summary()
    assert (
        s.equity.amount == D("100000.75")
        and s.equity.currency == "INR"
        and s.margin_available.amount == D("90000.5")
    )
    inst = next(i for i in await adapter.instrument_master() if i.key == "XNSE:RELIANCE").instrument
    q = await anext(adapter.stream_quotes([inst]))
    assert q.bid == D("2499.90") and q.ask == D("2500.00") and q.bid_size == 100
    bars = await adapter.history(inst, Timeframe.D1, datetime(2026, 9, 1, tzinfo=UTC), NOW)
    assert len(bars) == 4 and all(b.low <= b.close <= b.high for b in bars)
    with pytest.raises(AdapterError):
        await adapter.history(inst, Timeframe.M5, datetime(2026, 9, 1, tzinfo=UTC), NOW)


async def test_calls_before_connect_are_not_sent() -> None:
    fake = FakeUpstox()
    adapter = UpstoxAdapter(
        Secret(TOKEN), token_issued_at=NOW, transport=fake.transport, clock=FixedClock(NOW)
    )
    with pytest.raises(TransientError):
        await adapter.positions()
    assert fake.calls == []
    await adapter.aclose()
