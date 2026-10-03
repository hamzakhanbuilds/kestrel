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
from bot.brokers.ratelimit import RateLimiter, RateSpec
from bot.brokers.tradovate import TradovateAdapter
from bot.brokers.tradovate.adapter import status_for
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
from tests.brokers.fakes.tradovate import ACCOUNT_NAME, NOW, FakeTradovate, attach_market_data, jr

FAST = RateLimiter(
    {
        "default": RateSpec(D(10_000), 10_000),
        "orders": RateSpec(D(10_000), 10_000),
        "auth": RateSpec(D(10_000), 10_000),
    }
)


def build(
    fake: FakeTradovate,
    expires: timedelta = timedelta(minutes=70),
    clock: FixedClock | None = None,
    **over: Any,
) -> TradovateAdapter:
    kw: dict[str, Any] = {
        "token_expires_at": NOW + expires,
        "symbols": {"ESZ6": "XCME"},
        "paper": True,
        "transport": fake.transport,
        "clock": clock or FixedClock(NOW),
        "limiter": FAST,
        "poll_seconds": 0.001,
    }
    kw.update(over)
    return TradovateAdapter(Secret(fake.token), **kw)


async def make(**over: Any) -> tuple[TradovateAdapter, FakeTradovate]:
    fake = FakeTradovate()
    over.setdefault("md_connect", attach_market_data(fake))
    adapter = build(fake, **over)
    await adapter.connect()
    return adapter, fake


async def request(adapter: TradovateAdapter, **over: Any) -> OrderRequest:
    spec = next(s for s in await adapter.instrument_master() if s.key == "XCME:ESZ6")
    base: dict[str, Any] = {
        "client_order_id": new_client_order_id(Mode.PAPER),
        "mode": Mode.PAPER,
        "instrument": spec.instrument,
        "side": Side.BUY,
        "order_type": OrderType.LIMIT,
        "quantity": D(2),
        "limit_price": D("5400.00"),
        "product": ProductType.MARGIN,
        "time_in_force": TimeInForce.DAY,
        "strategy_id": "t",
        "strategy_version": "1",
        "created_at": NOW,
    }
    base.update(over)
    return OrderRequest(**base)


async def test_instrument_master_from_contract_product_and_maturity() -> None:
    adapter, _ = await make()
    (spec,) = await adapter.instrument_master()
    assert spec.key == "XCME:ESZ6" and spec.instrument.asset_class is AssetClass.FUTURE
    assert (
        spec.multiplier == D(50)
        and spec.tick_table is not None
        and spec.tick_table.tick_for(D(5500)) == D("0.25")
    )
    assert spec.instrument.expiry is not None and spec.instrument.expiry.isoformat() == "2026-12-18"
    assert spec.instrument.underlying == "ES" and spec.allows_short


async def test_unknown_contract_fails_the_master() -> None:
    fake = FakeTradovate()
    adapter = build(fake, symbols={"NQZ6": "XCME"})
    with pytest.raises(Exception, match=r"NQZ6|does not know|404"):
        await adapter.connect()
    await adapter.aclose()


async def test_paper_flag_selects_the_host_and_session_info() -> None:
    adapter, fake = await make()
    assert adapter.paper and fake.calls[0][1] == "/v1/account/list"
    health = await adapter.health()
    assert (
        health.ok
        and "demo" in health.detail
        and health.session_expires_at == adapter.session_expires_at
    )


async def test_token_is_renewed_before_it_lapses_and_expired_token_refused() -> None:
    adapter, fake = await make(expires=timedelta(minutes=5))
    assert fake.renewals == 1  # inside the 10-minute window at connect
    assert adapter.session_expires_at == NOW + timedelta(minutes=80)
    await adapter.account_summary()
    assert fake.renewals == 1  # the new token is good for a while
    clock = FixedClock(NOW)
    stale = build(FakeTradovate(), expires=timedelta(minutes=-1), clock=clock)
    with pytest.raises(AuthError, match="expired"):
        await stale.connect()
    await stale.aclose()


async def test_bad_token_is_an_auth_error() -> None:
    fake = FakeTradovate()
    adapter = TradovateAdapter(
        Secret("nope"),
        token_expires_at=NOW + timedelta(hours=1),
        symbols={"ESZ6": "XCME"},
        transport=fake.transport,
        clock=FixedClock(NOW),
        limiter=FAST,
    )
    with pytest.raises(AuthError):
        await adapter.connect()
    await adapter.aclose()


async def test_place_order_fields_and_lookup_by_clordid() -> None:
    adapter, fake = await make()
    req = await request(adapter, limit_price=D("5400.25"))
    ack = await adapter.place_order(req)
    sent = next(b for b in fake.bodies if b.get("clOrdId"))
    assert (
        sent["clOrdId"] == req.client_order_id
        and sent["symbol"] == "ESZ6"
        and sent["action"] == "Buy"
    )
    assert (
        sent["orderQty"] == 2
        and sent["orderType"] == "Limit"
        and sent["price"] == 5400.25
        and sent["timeInForce"] == "Day"
    )
    assert (
        sent["accountSpec"] == ACCOUNT_NAME and sent["isAutomated"] is True
    )  # only the open account was selected
    found = await adapter.order_status(req.client_order_id)
    assert (
        found is not None
        and found.broker_order_id == ack.broker_order_id
        and found.status is OrderStatus.ACKNOWLEDGED
    )
    assert (
        found.client_ref == req.client_order_id
        and found.limit_price == D("5400.25")
        and found.quantity == 2
    )
    assert await adapter.order_status(new_client_order_id(Mode.PAPER)) is None


async def test_order_shapes_and_validation_before_any_call() -> None:
    adapter, fake = await make()
    stop = await adapter.place_order(
        await request(
            adapter,
            order_type=OrderType.STOP,
            side=Side.SELL,
            limit_price=None,
            stop_price=D("5300"),
        )
    )
    assert stop.broker_order_id
    assert next(b for b in fake.bodies if b.get("orderType") == "Stop")["stopPrice"] == 5300
    before = len([c for c in fake.calls if c[1].endswith("placeorder")])
    for r in [
        await request(adapter, time_in_force=TimeInForce.GTD, expire_at=NOW + timedelta(days=1)),
        await request(
            adapter, order_type=OrderType.TRAILING_STOP, limit_price=None, trail_amount=D(5)
        ),
    ]:
        with pytest.raises(OrderRejectedError):
            await adapter.place_order(r)
    assert len([c for c in fake.calls if c[1].endswith("placeorder")]) == before


async def test_duplicate_guard_ambiguity_and_failure_reasons() -> None:
    adapter, fake = await make()
    req = await request(adapter)
    await adapter.place_order(req)
    with pytest.raises(OrderRejectedError) as dup:
        await adapter.place_order(req)
    assert dup.value.code == "DUPLICATE" and len(fake.orders) == 1
    fake.accept_then_drop = True
    lost = await request(adapter, limit_price=D("5390"))
    with pytest.raises(AmbiguousError):
        await adapter.place_order(lost)
    assert await adapter.order_status(lost.client_order_id) is not None and len(fake.orders) == 2
    with pytest.raises(OrderRejectedError) as bad:  # off-tick price: the venue says InvalidPrice
        await adapter.place_order(await request(adapter, limit_price=D("5400.10")))
    assert bad.value.code == "InvalidPrice"
    fake.fail_next, fake.fail_only = (
        [jr({"failureReason": "RiskCheckTimeout", "failureText": "timed out"})],
        "POST",
    )
    with pytest.raises(AmbiguousError):
        await adapter.place_order(await request(adapter, limit_price=D("5380")))
    fake.fail_next = [httpx.Response(503)]
    with pytest.raises(AmbiguousError):
        await adapter.place_order(await request(adapter, limit_price=D("5370")))


async def test_penalty_ticket_in_a_200_response_is_a_rate_limit() -> None:
    adapter, fake = await make()
    fake.fail_next, fake.fail_only = (
        [jr({"p-ticket": "abc", "p-time": 7, "p-message": "more than 20 requests per hour"})],
        "GET",
    )
    with pytest.raises(RateLimitError) as exc:
        await adapter.positions()
    assert exc.value.retry_after == timedelta(seconds=7)
    fake.fail_next = [jr({"p-ticket": "abc", "p-time": 7, "p-captcha": True})]
    with pytest.raises(RateLimitError) as captcha:
        await adapter.positions()
    assert captcha.value.retry_after == timedelta(hours=1)


async def test_fills_positions_and_partial_fill_status() -> None:
    adapter, fake = await make()
    req = await request(adapter, limit_price=D("5501"), quantity=D(3))
    ack = await adapter.place_order(req)
    status = await adapter.order_status(req.client_order_id)
    assert (
        status is not None
        and status.status is OrderStatus.FILLED
        and status.avg_fill_price == D("5500.0")
    )
    fills = await adapter.executions_since(NOW - timedelta(days=1))
    assert (
        len(fills) == 1
        and fills[0].client_order_id == req.client_order_id
        and fills[0].quantity == 3
        and fills[0].fill_id == "9000"
    )
    assert [(p.instrument.key, p.quantity, p.avg_price) for p in await adapter.positions()] == [
        ("XCME:ESZ6", D(3), D("5500.0"))
    ]
    working = await request(adapter, limit_price=D("5300"), quantity=D(4))
    ack2 = await adapter.place_order(working)
    fake.fill(int(ack2.broker_order_id or "0"), 1, D("5300"))
    part = await adapter.order_status(working.client_order_id)
    assert (
        part is not None
        and part.status is OrderStatus.PARTIALLY_FILLED
        and part.filled_quantity == 1
    )
    assert ack.broker_order_id != ack2.broker_order_id


async def test_modify_uses_the_latest_version_and_cancel() -> None:
    adapter, fake = await make()
    req = await request(adapter)
    ack = await adapter.place_order(req)
    await adapter.modify_order(ack.broker_order_id or "", OrderChanges(limit_price=D("5399.75")))
    status = await adapter.order_status(req.client_order_id)
    assert status is not None and status.limit_price == D("5399.75") and status.quantity == 2
    await adapter.cancel_order(ack.broker_order_id or "")
    done = await adapter.order_status(req.client_order_id)
    assert done is not None and done.status is OrderStatus.CANCELLED
    with pytest.raises(OrderRejectedError) as late:
        await adapter.cancel_order(ack.broker_order_id or "")
    assert late.value.code == "TooLate"
    assert [o.client_ref for o in await adapter.open_orders()] == []


def test_status_vocabulary() -> None:
    assert status_for("Filled", D(2), D(2)) is OrderStatus.FILLED
    assert status_for("Completed", D(2), D(2)) is OrderStatus.FILLED
    assert status_for("Completed", D(1), D(2)) is OrderStatus.UNKNOWN
    assert status_for("Working", D(0), D(2)) is OrderStatus.ACKNOWLEDGED
    assert status_for("Working", D(1), D(2)) is OrderStatus.PARTIALLY_FILLED
    assert status_for("PendingNew", D(0), D(2)) is OrderStatus.SUBMITTING
    assert status_for("Canceled", D(0), D(2)) is OrderStatus.CANCELLED
    assert status_for("Rejected", D(0), D(2)) is OrderStatus.REJECTED
    assert status_for("Unknown", D(0), D(2)) is OrderStatus.UNKNOWN


async def test_account_summary() -> None:
    adapter, _ = await make()
    s = await adapter.account_summary()
    assert (
        s.equity.amount == D("50000.75")
        and s.equity.currency == "USD"
        and s.margin_used.amount == D("1000.25")
    )
    assert s.margin_available.amount == D("49000.50") and s.account_id == ACCOUNT_NAME


async def test_history_comes_from_the_market_data_socket() -> None:
    """G-16 (docs read 2026-10-03): ``md/getChart`` over the market-data WebSocket."""
    adapter, fake = await make()
    inst = (await adapter.instrument_master())[0].instrument
    bars = await adapter.history(inst, Timeframe.D1, datetime(2026, 9, 1, tzinfo=UTC), NOW)
    assert len(bars) == 20 and all(b.instrument_key == inst.key for b in bars)
    assert [b.exchange_ts for b in bars] == sorted(b.exchange_ts for b in bars)
    assert bars[-1].close == D("5406") and bars[-1].volume == D(1000)  # up + down volume
    req = fake.chart_requests[0]
    assert req["symbol"] == "ESZ6" and req["chartDescription"]["underlyingType"] == "DailyBar"
    assert fake.md_urls == ["wss://md.tradovateapi.com/v1/websocket"]
    sock = fake.sockets[0]
    assert sock.sent[0] == f"authorize\n1\n\n{fake.token}" and sock.closed
    assert any(m.startswith("md/cancelChart") for m in sock.sent)  # the subscription is released
    with pytest.raises(NotSupportedError):
        await adapter.history(inst, Timeframe.W1, datetime(2026, 9, 1, tzinfo=UTC), NOW)


async def test_quotes_stream_from_the_market_data_socket() -> None:
    adapter, fake = await make()
    inst = (await adapter.instrument_master())[0].instrument
    quote = await anext(adapter.stream_quotes([inst]))
    assert quote.instrument_key == inst.key and quote.bid == D("5499.75") and quote.ask == D("5500")
    assert quote.bid_size == 7 and quote.ask_size == 12


async def test_a_refused_market_data_token_is_an_auth_error() -> None:
    adapter, fake = await make()
    fake.md_token = "something else"
    inst = (await adapter.instrument_master())[0].instrument
    with pytest.raises(AuthError):
        await adapter.history(inst, Timeframe.D1, datetime(2026, 9, 1, tzinfo=UTC), NOW)


async def test_calls_before_connect_are_not_sent() -> None:
    fake = FakeTradovate()
    adapter = build(fake)
    with pytest.raises(TransientError):
        await adapter.positions()
    assert fake.calls == []
    await adapter.aclose()
