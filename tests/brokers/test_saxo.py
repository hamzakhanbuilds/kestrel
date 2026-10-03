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
from bot.brokers.ratelimit import RateLimiter, RateSpec
from bot.brokers.saxo import SaxoAdapter, SaxoSymbol
from bot.brokers.saxo.adapter import status_for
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
from tests.brokers.fakes.saxo import ASSET, TOKEN, UIC, FakeSaxo, err

NOW = datetime(2026, 10, 1, 14, 0, tzinfo=UTC)
FAST = RateLimiter({"default": RateSpec(D(10_000), 10_000), "orders": RateSpec(D(10_000), 10_000)})
SYMBOLS = [
    SaxoSymbol(UIC, ASSET, "AAPL", "XNAS", "USD", tick_size=D("0.01")),
    SaxoSymbol(21, "FxSpot", "EURUSD", "FOREX", "USD", tick_size=D("0.00001")),
]


def build(
    fake: FakeSaxo, token: str = TOKEN, expires: timedelta = timedelta(hours=20), **over: Any
) -> SaxoAdapter:
    kw: dict[str, Any] = {
        "token_expires_at": NOW + expires,
        "symbols": SYMBOLS,
        "paper": True,
        "transport": fake.transport,
        "clock": FixedClock(NOW),
        "limiter": FAST,
        "poll_seconds": 0.001,
    }
    kw.update(over)
    return SaxoAdapter(Secret(token), **kw)


async def make(**over: Any) -> tuple[SaxoAdapter, FakeSaxo]:
    fake = FakeSaxo()
    adapter = build(fake, **over)
    await adapter.connect()
    return adapter, fake


async def request(adapter: SaxoAdapter, **over: Any) -> OrderRequest:
    spec = next(s for s in await adapter.instrument_master() if s.key == "XNAS:AAPL")
    base: dict[str, Any] = {
        "client_order_id": new_client_order_id(Mode.PAPER),
        "mode": Mode.PAPER,
        "instrument": spec.instrument,
        "side": Side.BUY,
        "order_type": OrderType.LIMIT,
        "quantity": D(10),
        "limit_price": D("180.00"),
        "product": ProductType.MARGIN,
        "time_in_force": TimeInForce.DAY,
        "strategy_id": "t",
        "strategy_version": "1",
        "created_at": NOW,
    }
    base.update(over)
    return OrderRequest(**base)


async def test_instrument_master_comes_from_the_supplied_symbols() -> None:
    adapter, _ = await make()
    specs = {s.key: s for s in await adapter.instrument_master()}
    assert set(specs) == {"XNAS:AAPL", "FOREX:EURUSD"}
    aapl = specs["XNAS:AAPL"]
    assert (
        aapl.tokens["saxo"] == "211|Stock"
        and aapl.instrument.asset_class is AssetClass.EQUITY
        and aapl.allows_short
    )
    assert aapl.tick_table is not None and aapl.tick_table.tick_for(D(190)) == D("0.01")
    assert specs["FOREX:EURUSD"].instrument.asset_class is AssetClass.FX


async def test_futures_need_an_expiry_and_unknown_asset_types_are_refused() -> None:
    fake = FakeSaxo()
    bad = build(fake, symbols=[SaxoSymbol(1, "ContractFutures", "ESZ6", "XCME", "USD")])
    with pytest.raises(AdapterError, match="expiry"):
        await bad.connect()
    await bad.aclose()
    odd = build(FakeSaxo(), symbols=[SaxoSymbol(1, "CfdOnIndex", "X", "FOREX", "USD")])
    with pytest.raises(AdapterError, match="not mapped"):
        await odd.connect()
    await odd.aclose()


async def test_session_selects_the_active_account_and_reports_expiry() -> None:
    adapter, _ = await make()
    health = await adapter.health()
    assert (
        health.ok
        and "sim" in health.detail
        and health.session_expires_at == NOW + timedelta(hours=20)
    )
    assert (await adapter.account_summary()).account_id == "ACC1"
    with pytest.raises(AuthError, match="expired"):
        await build(FakeSaxo(), expires=timedelta(minutes=-1)).connect()
    with pytest.raises(AuthError):
        await build(FakeSaxo(), token="wrong").connect()
    adapter.update_token(Secret(TOKEN), NOW + timedelta(hours=40))
    assert adapter.session_expires_at == NOW + timedelta(hours=40)


async def test_place_order_documented_fields_and_externalreference_lookup() -> None:
    adapter, fake = await make()
    req = await request(adapter, limit_price=D("180.05"))
    ack = await adapter.place_order(req)
    sent = fake.working[ack.broker_order_id or ""]["_bag"]
    assert sent["ExternalReference"] == req.client_order_id and len(sent["ExternalReference"]) <= 50
    assert (
        sent["Uic"] == 211
        and sent["AssetType"] == "Stock"
        and sent["BuySell"] == "Buy"
        and sent["Amount"] == 10
    )
    assert (
        sent["OrderType"] == "Limit"
        and sent["OrderPrice"] == 180.05
        and sent["OrderDuration"] == {"DurationType": "DayOrder"}
    )
    assert sent["AccountKey"] == "AK1" and sent["ManualOrder"] is False
    found = await adapter.order_status(req.client_order_id)
    assert (
        found is not None
        and found.status is OrderStatus.ACKNOWLEDGED
        and found.client_ref == req.client_order_id
    )
    assert found.limit_price == D("180.05")
    assert await adapter.order_status(new_client_order_id(Mode.PAPER)) is None


async def test_stop_and_stop_limit_prices_and_unsupported_shapes() -> None:
    adapter, fake = await make()
    stop = await adapter.place_order(
        await request(
            adapter,
            order_type=OrderType.STOP,
            side=Side.SELL,
            limit_price=None,
            stop_price=D("170"),
        )
    )
    assert fake.working[stop.broker_order_id or ""]["_bag"]["OrderPrice"] == 170
    sl = await adapter.place_order(
        await request(
            adapter,
            order_type=OrderType.STOP_LIMIT,
            side=Side.SELL,
            limit_price=D("169"),
            stop_price=D("170"),
            quantity=D(5),
        )
    )
    bag = fake.working[sl.broker_order_id or ""]["_bag"]
    assert bag["OrderPrice"] == 170 and bag["StopLimitPrice"] == 169
    before = len([c for c in fake.calls if c == ("POST", "/trade/v2/orders")])
    for r in [
        await request(adapter, time_in_force=TimeInForce.GTD, expire_at=NOW + timedelta(days=1)),
        await request(
            adapter, order_type=OrderType.TRAILING_STOP, limit_price=None, trail_amount=D(5)
        ),
    ]:
        with pytest.raises(OrderRejectedError):
            await adapter.place_order(r)
    assert len([c for c in fake.calls if c == ("POST", "/trade/v2/orders")]) == before


async def test_request_id_makes_a_retry_idempotent_and_references_are_not_unique_so_the_guard_matters() -> (
    None
):
    adapter, fake = await make()
    req = await request(adapter)
    first = await adapter.place_order(req)
    assert [h for h in fake.bodies if h.get("ExternalReference") == req.client_order_id]
    with pytest.raises(
        OrderRejectedError
    ) as dup:  # Saxo would accept a second one: the adapter's guard refuses
        await adapter.place_order(req)
    assert dup.value.code == "DUPLICATE" and len(fake.working) == 1
    assert first.broker_order_id


async def test_ambiguity_uncertain_trade_and_rejections() -> None:
    adapter, fake = await make()
    fake.accept_then_drop = True
    lost = await request(adapter, limit_price=D("179"))
    with pytest.raises(AmbiguousError):
        await adapter.place_order(lost)
    assert await adapter.order_status(lost.client_order_id) is not None and len(fake.working) == 1
    with pytest.raises(OrderRejectedError) as tick:
        await adapter.place_order(await request(adapter, limit_price=D("178.123")))
    assert tick.value.code == "PriceNotInTickSizeIncrements"
    fake.fail_next, fake.fail_only = [err("TradeNotCompleted", "status uncertain")], "POST"
    with pytest.raises(AmbiguousError):
        await adapter.place_order(await request(adapter, limit_price=D("177")))
    fake.fail_next = [httpx.Response(503)]
    with pytest.raises(AmbiguousError):
        await adapter.place_order(await request(adapter, limit_price=D("176")))
    fake.fail_next = [httpx.Response(429, headers={"Retry-After": "2"})]
    with pytest.raises(RateLimitError):
        await adapter.place_order(await request(adapter, limit_price=D("175")))
    fake.fail_next = [err("DuplicateOrder", "identical", 409)]
    with pytest.raises(OrderRejectedError) as conflict:
        await adapter.place_order(await request(adapter, limit_price=D("174")))
    assert conflict.value.code == "DUPLICATE"


async def test_fill_status_fills_and_positions() -> None:
    adapter, _ = await make()
    req = await request(adapter, limit_price=D("191"))
    await adapter.place_order(req)
    done = await adapter.order_status(
        req.client_order_id
    )  # no longer working: read from the activity log
    assert (
        done is not None
        and done.status is OrderStatus.FILLED
        and done.avg_fill_price == D("190.00")
        and done.filled_quantity == 10
    )
    fills = await adapter.executions_since(NOW - timedelta(days=1))
    assert (
        len(fills) == 1
        and fills[0].client_order_id == req.client_order_id
        and fills[0].quantity == 10
    )
    assert [(p.instrument.key, p.quantity, p.avg_price) for p in await adapter.positions()] == [
        ("XNAS:AAPL", D(10), D("190.00"))
    ]


async def test_partial_fill_is_visible_on_the_working_order() -> None:
    adapter, fake = await make()
    req = await request(adapter, limit_price=D("180"), quantity=D(10))
    ack = await adapter.place_order(req)
    fake.fill(ack.broker_order_id or "", D(4), D("180"))
    part = await adapter.order_status(req.client_order_id)
    assert (
        part is not None
        and part.status is OrderStatus.PARTIALLY_FILLED
        and part.filled_quantity == 4
    )


async def test_modify_and_cancel() -> None:
    adapter, _ = await make()
    req = await request(adapter)
    ack = await adapter.place_order(req)
    await adapter.modify_order(ack.broker_order_id or "", OrderChanges(limit_price=D("181.50")))
    status = await adapter.order_status(req.client_order_id)
    assert status is not None and status.limit_price == D("181.50")
    await adapter.cancel_order(ack.broker_order_id or "")
    done = await adapter.order_status(req.client_order_id)
    assert done is not None and done.status is OrderStatus.CANCELLED
    with pytest.raises(OrderRejectedError):
        await adapter.cancel_order(ack.broker_order_id or "")


def test_status_vocabulary() -> None:
    assert status_for("FinalFill", D(10)) is OrderStatus.FILLED
    assert status_for("Fill", D(3)) is OrderStatus.PARTIALLY_FILLED
    assert status_for("Working", D(0)) is OrderStatus.ACKNOWLEDGED
    assert status_for("Working", D(2)) is OrderStatus.PARTIALLY_FILLED
    assert status_for("Placed", D(0)) is OrderStatus.SUBMITTING
    assert status_for("Cancelled", D(0)) is OrderStatus.CANCELLED
    assert status_for("Rejected", D(0)) is OrderStatus.REJECTED
    assert status_for("Mystery", D(0)) is OrderStatus.UNKNOWN


async def test_account_quotes_history() -> None:
    adapter, _ = await make()
    s = await adapter.account_summary()
    assert (
        s.equity.amount == D("100000.5")
        and s.margin_used.amount == D("5000.0")
        and s.margin_available.amount == D("75000.0")
    )
    inst = next(i for i in await adapter.instrument_master() if i.key == "XNAS:AAPL").instrument
    q = await anext(adapter.stream_quotes([inst]))
    assert q.bid == D("189.99") and q.ask == D("190.00")
    bars = await adapter.history(inst, Timeframe.D1, datetime(2026, 9, 1, tzinfo=UTC), NOW)
    assert len(bars) == 4 and all(b.low <= b.close <= b.high for b in bars)
    with pytest.raises(AdapterError):
        await adapter.history(inst, Timeframe.W1, datetime(2026, 9, 1, tzinfo=UTC), NOW)


async def test_calls_before_connect_are_not_sent() -> None:
    fake = FakeSaxo()
    adapter = build(fake)
    with pytest.raises(TransientError):
        await adapter.positions()
    assert fake.calls == []
    await adapter.aclose()
