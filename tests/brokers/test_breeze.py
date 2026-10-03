from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import httpx
import pytest

from bot.brokers.base import (
    AmbiguousError,
    AuthError,
    NotSupportedError,
    OrderChanges,
    OrderRejectedError,
    RateLimitError,
    TransientError,
)
from bot.brokers.breeze import BreezeAdapter
from bot.brokers.breeze.adapter import status_for
from bot.brokers.ratelimit import RateLimiter, RateSpec
from bot.core.clock import FixedClock
from bot.core.enums import (
    AssetClass,
    Mode,
    OrderStatus,
    OrderType,
    ProductType,
    Side,
    TimeInForce,
)
from bot.core.ids import new_client_order_id
from bot.core.orders import OrderRequest
from bot.core.secrets import Secret
from tests.brokers.fakes.breeze import APP_KEY, SECRET, SESSION, FakeBreeze, fail

NOW = datetime(2026, 10, 1, 14, 0, tzinfo=UTC)  # 19:30 IST
FAST = RateLimiter({"default": RateSpec(D(10_000), 10_000), "orders": RateSpec(D(10_000), 10_000)})


def build(
    fake: FakeBreeze, session: str = SESSION, issued: datetime | None = None
) -> BreezeAdapter:
    return BreezeAdapter(
        APP_KEY,
        Secret(SECRET),
        Secret(session),
        token_issued_at=issued or NOW - timedelta(hours=1),
        transport=fake.transport,
        clock=FixedClock(NOW),
        limiter=FAST,
        poll_seconds=0.001,
    )


async def make() -> tuple[BreezeAdapter, FakeBreeze]:
    fake = FakeBreeze()
    adapter = build(fake)
    await adapter.connect()
    return adapter, fake


async def request(adapter: BreezeAdapter, key: str = "XNSE:RELIANCE", **over: Any) -> OrderRequest:
    spec = next(s for s in await adapter.instrument_master() if s.key == key)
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


async def test_security_master_from_zip() -> None:
    adapter, _ = await make()
    specs = {s.key: s for s in await adapter.instrument_master()}
    assert set(specs) == {
        "XNSE:RELIANCE",
        "XNSE:TCS",
        "XNSE:NIFTY27OCT26FUT",
        "XNSE:NIFTY27OCT2625000CE",
    }
    rel = specs["XNSE:RELIANCE"]
    assert (
        rel.tokens["breeze"] == "nse|relind|cash|||" and rel.lot_size == 1
    )  # ICICI code in the token
    assert rel.tick_table is not None and rel.tick_table.tick_for(D(2500)) == D("0.05")
    fut = specs["XNSE:NIFTY27OCT26FUT"]
    assert fut.instrument.asset_class is AssetClass.FUTURE and fut.lot_size == 75
    assert fut.instrument.expiry is not None and fut.instrument.expiry.isoformat() == "2026-10-27"
    opt = specs["XNSE:NIFTY27OCT2625000CE"]
    assert opt.instrument.strike == D(25000) and opt.instrument.asset_class is AssetClass.OPTION


async def test_master_failures_are_transient() -> None:
    fake = FakeBreeze()
    fake.master_status = 503
    adapter = build(fake)
    with pytest.raises(TransientError):
        await adapter.connect()
    await adapter.aclose()


async def test_signed_requests_session_expiry_and_bad_session() -> None:
    adapter, fake = await make()
    assert fake.bad_checksums == 0  # every request carried a valid X-Checksum over its exact body
    assert (await adapter.health()).session_expires_at == adapter.session_expires_at
    with pytest.raises(AuthError, match="expired"):
        await build(FakeBreeze(), issued=NOW - timedelta(days=2)).connect()
    with pytest.raises(AuthError):
        await build(FakeBreeze(), session="wrong").connect()


async def test_place_order_fields_and_remark_round_trip() -> None:
    adapter, fake = await make()
    req = await request(adapter, limit_price=D("2000.05"))
    ack = await adapter.place_order(req)
    sent = fake.orders[ack.broker_order_id or ""]["_bag"]
    assert (
        sent["user_remark"] == adapter.client_ref(req.client_order_id)
        and " " not in sent["user_remark"]
    )
    assert (
        sent["stock_code"] == "RELIND"
        and sent["exchange_code"] == "NSE"
        and sent["product"] == "cash"
    )
    assert sent["action"] == "buy" and sent["order_type"] == "limit" and sent["validity"] == "day"
    assert sent["quantity"] == "10" and sent["price"] == "2000.05"
    found = await adapter.order_status(req.client_order_id)
    assert found is not None and found.status is OrderStatus.ACKNOWLEDGED
    assert found.client_ref == adapter.client_ref(req.client_order_id)


async def test_derivative_order_carries_expiry_right_and_strike() -> None:
    adapter, fake = await make()
    req = await request(
        adapter, key="XNSE:NIFTY27OCT2625000CE", product=ProductType.NRML, limit_price=D("100")
    )
    fake.orders.clear()
    # the fake only knows RELIND; the body is what matters here
    with pytest.raises(AmbiguousError):
        await adapter.place_order(req)
    sent = fake.bodies[-1]
    assert (
        sent["exchange_code"] == "NFO" and sent["product"] == "options" and sent["right"] == "call"
    )
    assert sent["strike_price"] == "25000" and sent["expiry_date"].startswith("2026-10-27")


async def test_market_orders_and_unsupported_shapes_refused_before_any_call() -> None:
    adapter, fake = await make()
    for r in [
        await request(adapter, order_type=OrderType.MARKET, limit_price=None),
        await request(adapter, product=ProductType.MIS),
        await request(adapter, time_in_force=TimeInForce.GTC),
        await request(
            adapter,
            order_type=OrderType.STOP,
            side=Side.SELL,
            limit_price=None,
            stop_price=D("2400"),
        ),
    ]:
        with pytest.raises(OrderRejectedError):
            await adapter.place_order(r)
    assert ("POST", "/breezeapi/api/v1/order") not in fake.calls
    sl = await adapter.place_order(
        await request(
            adapter,
            order_type=OrderType.STOP_LIMIT,
            side=Side.SELL,
            limit_price=D("2390"),
            stop_price=D("2400"),
        )
    )
    bag = fake.orders[sl.broker_order_id or ""]["_bag"]
    assert bag["order_type"] == "stoploss" and bag["stoploss"] == "2400"


async def test_duplicate_guard_ambiguity_and_error_answers_on_orders() -> None:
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
    fake.fail_next, fake.fail_only = [fail("Invalid stock code")], "POST"
    with pytest.raises(AmbiguousError):  # the body cannot tell validation from a system error
        await adapter.place_order(await request(adapter, limit_price=D("1980")))
    fake.fail_next = [httpx.Response(502)]
    with pytest.raises(AmbiguousError):
        await adapter.place_order(await request(adapter, limit_price=D("1970")))


async def test_marketable_limit_fills_and_fills_are_derived_from_executed_quantity() -> None:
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
    assert len(fills) == 1 and fills[0].quantity == 10 and fills[0].price == D("2500.00")
    assert fills[0].client_order_id == adapter.client_ref(req.client_order_id)
    assert await adapter.executions_since(NOW - timedelta(days=1)) == []  # reported once
    assert [(p.instrument.key, p.quantity) for p in await adapter.positions()] == [
        ("XNSE:RELIANCE", D(10))
    ]
    assert fake.positions["p"]["qty"] == 10


async def test_partial_fills_report_each_slice_at_its_own_price() -> None:
    adapter, fake = await make()
    req = await request(adapter, limit_price=D("2000"))
    ack = await adapter.place_order(req)
    oid = ack.broker_order_id or ""
    fake.partial_fill(oid, 4, D("2000"))
    first = await adapter.executions_since(NOW - timedelta(days=1))
    fake.partial_fill(oid, 6, D("2010"))
    second = await adapter.executions_since(NOW - timedelta(days=1))
    assert [(f.quantity, f.price) for f in first] == [(D(4), D("2000"))]
    assert [(f.quantity, f.price) for f in second] == [(D(6), D("2010"))]
    assert first[0].fill_id != second[0].fill_id
    done = await adapter.order_status(req.client_order_id)
    assert done is not None and done.status is OrderStatus.FILLED


async def test_short_position_is_negative() -> None:
    adapter, _ = await make()
    await adapter.place_order(await request(adapter, side=Side.SELL, limit_price=D("2400")))
    positions = await adapter.positions()
    assert [(p.instrument.key, p.quantity) for p in positions] == [("XNSE:RELIANCE", D(-10))]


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
    with pytest.raises(AmbiguousError):
        await adapter.cancel_order(ack.broker_order_id or "")


async def test_daily_call_budget_stops_reads_but_keeps_a_reserve_for_orders() -> None:
    adapter, _ = await make()
    adapter._calls_day = (NOW.astimezone(UTC).date(), 4_800)  # noqa: SLF001
    with pytest.raises(RateLimitError):
        await adapter.positions()
    req = await request(adapter)
    await adapter.place_order(req)  # order actions still go through on the reserve
    adapter._calls_day = (NOW.astimezone(UTC).date(), 5_000)  # noqa: SLF001
    with pytest.raises(RateLimitError):
        await adapter.place_order(await request(adapter, limit_price=D("1990")))


def test_status_vocabulary() -> None:
    assert status_for("Executed", D(10)) is OrderStatus.FILLED
    assert status_for("Partially Executed", D(3)) is OrderStatus.PARTIALLY_FILLED
    assert status_for("Ordered", D(0)) is OrderStatus.ACKNOWLEDGED
    assert status_for("Queued", D(0)) is OrderStatus.ACKNOWLEDGED
    assert status_for("Requested", D(0)) is OrderStatus.SUBMITTING
    assert status_for("Partially Executed And Cancelled", D(3)) is OrderStatus.CANCELLED
    assert status_for("Expired", D(0)) is OrderStatus.CANCELLED
    assert status_for("Rejected", D(0)) is OrderStatus.REJECTED
    assert status_for("Freezed", D(0)) is OrderStatus.UNKNOWN


async def test_account_quotes_and_history_not_implemented() -> None:
    adapter, _ = await make()
    s = await adapter.account_summary()
    assert (
        s.equity.amount == D("100000.75")
        and s.margin_used.amount == D("10000.25")
        and s.equity.currency == "INR"
    )
    assert s.margin_available.amount == D("69999.75")
    inst = next(i for i in await adapter.instrument_master() if i.key == "XNSE:RELIANCE").instrument
    q = await anext(adapter.stream_quotes([inst]))
    assert q.bid == D("2499.90") and q.ask == D("2500.00") and q.ask_size == 200
    # history exists since Task 7 (G-16): test_history_comes_from_historicalcharts_in_chunks


async def test_calls_before_connect_are_not_sent() -> None:
    fake = FakeBreeze()
    adapter = build(fake)
    with pytest.raises(TransientError):
        await adapter.positions()
    assert fake.calls == []
    await adapter.aclose()


async def test_history_comes_from_historicalcharts_in_chunks() -> None:
    """G-16 (docs read 2026-10-03): ``GET /historicalcharts``; rows are exchange-local (IST) times."""
    from bot.core.enums import Timeframe  # noqa: PLC0415

    adapter, fake = await make()
    spec = next(iter(await adapter.instrument_master()))
    start = NOW - timedelta(days=30)
    bars = await adapter.history(spec.instrument, Timeframe.D1, start, NOW)
    assert len(bars) == 29 and [b.exchange_ts for b in bars] == sorted(b.exchange_ts for b in bars)
    first = bars[0]
    assert first.exchange_ts.hour == 18 and first.exchange_ts.minute == 30  # 00:00 IST in UTC
    assert first.close == first.open + 2 and first.volume == 1951
    req = fake.history_requests[0]
    assert req["interval"] == "1day" and req["stock_code"] and req["exchange_code"] == "NSE"
    await adapter.history(spec.instrument, Timeframe.M1, NOW - timedelta(days=5), NOW)
    assert len(fake.history_requests) == 1 + 3  # five days of minute bars in two-day chunks
    assert fake.history_requests[-1]["interval"] == "1minute"
    with pytest.raises(NotSupportedError):
        await adapter.history(spec.instrument, Timeframe.H4, start, NOW)
