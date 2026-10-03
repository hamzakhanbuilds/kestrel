from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal as D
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
from bot.brokers.oanda import OandaAdapter
from bot.brokers.oanda import mapping as m
from bot.brokers.ratelimit import RateLimiter, RateSpec
from bot.core.clock import FixedClock
from bot.core.enums import Mode, OrderStatus, OrderType, Side, Timeframe, TimeInForce
from bot.core.ids import new_client_order_id
from bot.core.orders import OrderRequest
from bot.core.secrets import Secret
from tests.brokers.fakes.oanda import ACCOUNT, TOKEN, FakeOanda

NOW = datetime(2026, 10, 1, 22, 0, tzinfo=UTC)


async def make(token: str = TOKEN) -> tuple[OandaAdapter, FakeOanda]:
    fake = FakeOanda()
    adapter = OandaAdapter(
        ACCOUNT, Secret(token), paper=True, transport=fake.transport, clock=FixedClock(NOW),
        limiter=RateLimiter({"default": RateSpec(D(10_000), 10_000)}), poll_seconds=0.001,
    )  # fmt: skip
    await adapter.connect()
    return adapter, fake


async def request(adapter: OandaAdapter, **over: Any) -> OrderRequest:
    spec = next(s for s in await adapter.instrument_master() if s.key == "FOREX:EUR/USD")
    base: dict[str, Any] = {
        "client_order_id": new_client_order_id(Mode.PAPER), "mode": Mode.PAPER,
        "instrument": spec.instrument, "side": Side.BUY, "order_type": OrderType.LIMIT,
        "quantity": D(1000), "limit_price": D("1.05000"), "time_in_force": TimeInForce.GTC,
        "strategy_id": "t", "strategy_version": "1", "created_at": NOW,
    }  # fmt: skip
    base.update(over)
    return OrderRequest(**base)


def oid(ack: Any) -> str:
    assert ack.broker_order_id
    return str(ack.broker_order_id)


# ------------------------------------------------------------------ connection and auth
async def test_bad_token_is_an_auth_error() -> None:
    with pytest.raises(AuthError):
        await make(token="wrong")


async def test_rate_limit_is_surfaced_with_retry_after() -> None:
    adapter, fake = await make()
    fake.fail_next = [
        httpx.Response(429, headers={"Retry-After": "2"}, json={"errorMessage": "slow"})
    ]
    with pytest.raises(RateLimitError) as info:
        await adapter.account_summary()
    assert info.value.retry_after is not None and info.value.retry_after.total_seconds() == 2


async def test_calls_before_connect_are_not_sent() -> None:
    fake = FakeOanda()
    adapter = OandaAdapter(ACCOUNT, Secret(TOKEN), transport=fake.transport)
    with pytest.raises(TransientError):
        await adapter.positions()
    assert not fake.calls


async def test_live_adapter_loses_the_paper_capability() -> None:
    from bot.core.enums import Capability

    live = OandaAdapter(ACCOUNT, Secret(TOKEN), paper=False)
    assert Capability.PAPER not in live.capabilities
    assert Capability.PAPER in OandaAdapter(ACCOUNT, Secret(TOKEN)).capabilities
    await live.aclose()


# ------------------------------------------------------------------ instrument master
async def test_master_keeps_only_describable_currency_pairs() -> None:
    adapter, _ = await make()
    specs = {s.key: s for s in await adapter.instrument_master()}
    assert set(specs) == {"FOREX:EUR/USD", "FOREX:USD/JPY"}  # metal, CFD and unknown ZZZ skipped
    eur = specs["FOREX:EUR/USD"]
    assert eur.instrument.currency == "USD" and eur.tick_table is not None
    assert eur.tick_table.tick_for(D("1.08")) == D("0.00001")
    assert eur.lot_size == 1 and eur.freeze_quantity == D(100_000_000) and eur.allows_short
    assert specs["FOREX:USD/JPY"].instrument.currency == "JPY"
    assert specs["FOREX:USD/JPY"].tick_table.tick_for(D(150)) == D("0.001")  # type: ignore[union-attr]


def test_naming_round_trip() -> None:
    assert m.oanda_name("EUR/USD") == "EUR_USD" and m.symbol_of("EUR_USD") == "EUR/USD"
    assert m.instrument_key("USD_JPY") == "FOREX:USD/JPY"
    assert m.parse_time("2026-10-01T15:00:00.123456789Z") == datetime(
        2026, 10, 1, 15, 0, 0, 123456, tzinfo=UTC
    )


# ------------------------------------------------------------------ orders
async def test_sell_sends_negative_units_and_our_reference() -> None:
    adapter, fake = await make()
    req = await request(adapter, side=Side.SELL, limit_price=D("1.20000"))
    await adapter.place_order(req)
    order = next(iter(fake.orders.values()))
    assert order["units"] == "-1000" and order["clientExtensions"]["id"] == req.client_order_id


async def test_market_orders_are_fok_unless_ioc_and_resting_day_is_gfd() -> None:
    adapter, fake = await make()
    market = await request(
        adapter, order_type=OrderType.MARKET, limit_price=None, time_in_force=TimeInForce.DAY
    )
    ack = await adapter.place_order(market)
    assert ack.status is OrderStatus.FILLED
    assert fake.orders[oid(ack)]["timeInForce"] == "FOK"
    resting = await adapter.place_order(await request(adapter, time_in_force=TimeInForce.DAY))
    assert fake.orders[oid(resting)]["timeInForce"] == "GFD"
    assert m.tif_for(OrderType.MARKET, TimeInForce.IOC) == "IOC"


async def test_reduce_only_maps_to_position_fill() -> None:
    adapter, fake = await make()
    await adapter.place_order(await request(adapter, order_type=OrderType.MARKET, limit_price=None))
    close = await request(
        adapter, order_type=OrderType.MARKET, limit_price=None, side=Side.SELL, reduce_only=True
    )
    ack = await adapter.place_order(close)
    assert (
        fake.orders[oid(ack)]["positionFill"] == "REDUCE_ONLY" and ack.status is OrderStatus.FILLED
    )
    again = await request(
        adapter, order_type=OrderType.MARKET, limit_price=None, side=Side.SELL, reduce_only=True
    )
    with pytest.raises(OrderRejectedError):  # nothing left to reduce
        await adapter.place_order(again)


async def test_stop_order_uses_the_stop_price() -> None:
    adapter, fake = await make()
    stop = await request(adapter, order_type=OrderType.STOP, side=Side.SELL, limit_price=None,
                         stop_price=D("1.07000"))  # fmt: skip
    ack = await adapter.place_order(stop)
    assert fake.orders[oid(ack)]["type"] == "STOP" and fake.orders[oid(ack)]["price"] == "1.07000"
    found = await adapter.order_status(stop.client_order_id)
    assert (
        found is not None
        and found.order_type is OrderType.STOP
        and found.stop_price == D("1.07000")
    )


async def test_unsupported_shapes_are_refused_before_any_request() -> None:
    adapter, fake = await make()
    stop_limit = await request(adapter, order_type=OrderType.STOP_LIMIT, stop_price=D("1.07"))
    trailing = await request(adapter, order_type=OrderType.TRAILING_STOP, limit_price=None,
                             trail_amount=D("0.001"))  # fmt: skip
    before = len(fake.calls)
    for req in (stop_limit, trailing):
        with pytest.raises(NotSupportedError):
            await adapter.place_order(req)
    assert len(fake.calls) == before


async def test_reject_carries_the_reason_code() -> None:
    adapter, fake = await make()
    req = await request(adapter)
    fake.fail_next = [httpx.Response(400, json={"orderRejectTransaction": {"rejectReason": "INSUFFICIENT_MARGIN"},
                                                "errorMessage": "Insufficient margin"})]  # fmt: skip
    with pytest.raises(OrderRejectedError) as info:
        await adapter.place_order(req)
    assert info.value.code == "INSUFFICIENT_MARGIN"


async def test_duplicate_guard_and_exchange_side_duplicate() -> None:
    adapter, fake = await make()
    req = await request(adapter)
    await adapter.place_order(req)
    with pytest.raises(OrderRejectedError) as info:
        await adapter.place_order(req)
    assert info.value.code == "DUPLICATE" and len(fake.orders) == 1
    unguarded, fake2 = await make()
    unguarded._guard = False  # noqa: SLF001
    r2 = await request(unguarded)
    await unguarded.place_order(r2)
    with pytest.raises(OrderRejectedError) as info2:
        await unguarded.place_order(r2)
    assert info2.value.code == "CLIENT_ORDER_ID_ALREADY_EXISTS" and len(fake2.orders) == 1


async def test_timeout_after_accept_is_ambiguous_and_status_finds_it() -> None:
    adapter, fake = await make()
    fake.accept_then_drop = True
    req = await request(adapter)
    with pytest.raises(AmbiguousError):
        await adapter.place_order(req)
    found = await adapter.order_status(req.client_order_id)
    assert found is not None and found.status is OrderStatus.ACKNOWLEDGED
    assert len(fake.orders) == 1


async def test_server_error_on_submit_is_ambiguous_but_not_on_reads() -> None:
    adapter, fake = await make()
    fake.fail_next, fake.fail_only = [httpx.Response(503, text="down")], "POST"
    with pytest.raises(AmbiguousError):
        await adapter.place_order(await request(adapter))
    fake.fail_next, fake.fail_only = [httpx.Response(503, text="down")], "GET"
    with pytest.raises(TransientError):
        await adapter.account_summary()


async def test_replace_gives_a_new_id_and_the_original_client_id_still_resolves() -> None:
    adapter, fake = await make()
    req = await request(adapter)
    ack = await adapter.place_order(req)
    new = await adapter.modify_order(oid(ack), OrderChanges(limit_price=D("1.04000")))
    assert oid(new) != oid(ack) and new.client_order_id == req.client_order_id
    status = await adapter.order_status(req.client_order_id)  # follows replacedByOrderID
    assert (
        status is not None
        and status.limit_price == D("1.04000")
        and status.broker_order_id == oid(new)
    )
    assert status.client_ref == req.client_order_id
    opens = await adapter.open_orders()  # the child maps back to our id via replacesOrderID
    assert [o.client_ref for o in opens] == [req.client_order_id]
    with pytest.raises(NotSupportedError):
        await adapter.modify_order(oid(new), OrderChanges(order_type=OrderType.MARKET))
    assert fake.orders[oid(ack)]["state"] == "CANCELLED"


async def test_cancel_and_cancel_of_a_missing_order() -> None:
    adapter, _ = await make()
    ack = await adapter.place_order(await request(adapter))
    await adapter.cancel_order(oid(ack))
    with pytest.raises(OrderRejectedError):
        await adapter.cancel_order(oid(ack))
    with pytest.raises(OrderRejectedError) as info:
        await adapter.cancel_order("99999")
    assert info.value.code == "404"


async def test_filled_orders_report_quantity_and_average_price() -> None:
    adapter, _ = await make()
    req = await request(adapter, order_type=OrderType.MARKET, limit_price=None)
    await adapter.place_order(req)
    status = await adapter.order_status(req.client_order_id)
    assert status is not None and status.status is OrderStatus.FILLED
    assert status.filled_quantity == 1000 and status.avg_fill_price == D("1.08510")


async def test_unknown_client_id_is_none_and_unknown_symbol_is_refused() -> None:
    adapter, fake = await make()
    assert await adapter.order_status(new_client_order_id(Mode.PAPER)) is None
    req = await request(adapter)
    bad = req.model_copy(
        update={"instrument": req.instrument.model_copy(update={"symbol": "NOP/USD"})}
    )
    with pytest.raises(OrderRejectedError):
        await adapter.place_order(bad)
    assert not fake.orders


# ------------------------------------------------------------------ account and positions
async def test_account_summary_uses_nav_for_equity() -> None:
    adapter, _ = await make()
    s = await adapter.account_summary()
    assert (
        s.equity.amount == D("100050")
        and s.cash.amount == D("100000")
        and s.equity.currency == "USD"
    )


async def test_positions_long_short_flat_and_hedged() -> None:
    adapter, fake = await make()
    assert await adapter.positions() == []
    await adapter.place_order(await request(adapter, order_type=OrderType.MARKET, limit_price=None))
    longs = await adapter.positions()
    assert [(p.instrument.key, p.quantity, p.avg_price) for p in longs] == [
        ("FOREX:EUR/USD", D(1000), D("1.08510"))
    ]
    await adapter.place_order(await request(adapter, order_type=OrderType.MARKET, limit_price=None,
                                            side=Side.SELL, quantity=D(3000)))  # fmt: skip
    short = (await adapter.positions())[0]
    assert short.quantity == D(-2000)
    fake.positions["EUR_USD"] = {"units": D(0), "avg": D(0)}
    assert await adapter.positions() == []
    original = fake._open_positions  # noqa: SLF001
    fake._open_positions = lambda: [{"instrument": "EUR_USD", "long": {"units": "5", "averagePrice": "1.1"},  # type: ignore[method-assign]  # noqa: SLF001
                                     "short": {"units": "-5", "averagePrice": "1.1"}}]  # fmt: skip
    with pytest.raises(AdapterError, match="hedged"):
        await adapter.positions()
    fake._open_positions = original  # type: ignore[method-assign]  # noqa: SLF001


# ------------------------------------------------------------------ fills and data
async def test_fills_after_a_cursor_carry_our_client_id_and_advance_it() -> None:
    adapter, _ = await make()
    req = await request(adapter, order_type=OrderType.MARKET, limit_price=None)
    cursor = adapter._cursor  # noqa: SLF001
    assert cursor is not None
    await adapter.place_order(req)
    fills = await adapter.executions_after(cursor)
    assert len(fills) == 1
    f = fills[0]
    assert f.client_order_id == req.client_order_id and f.quantity == 1000
    assert f.price == D("1.08510") and f.side is Side.BUY
    assert await adapter.executions_after(adapter._cursor or "0") == []  # noqa: SLF001  (nothing new)


async def test_executions_since_follows_pages() -> None:
    adapter, _ = await make()
    await adapter.place_order(await request(adapter, order_type=OrderType.MARKET, limit_price=None))
    fills = await adapter.executions_since(datetime(2026, 9, 1, tzinfo=UTC))
    assert len(fills) == 1


async def test_stream_fills_yields_new_fills() -> None:
    adapter, _ = await make()
    stream = adapter.stream_fills()
    await adapter.place_order(await request(adapter, order_type=OrderType.MARKET, limit_price=None))
    fill = await anext(stream)
    assert fill.quantity == 1000
    await stream.aclose()  # type: ignore[attr-defined]


async def test_history_has_only_complete_bars_in_order() -> None:
    adapter, _ = await make()
    inst = (await adapter.instrument_master())[0].instrument
    bars = await adapter.history(
        inst, Timeframe.D1, datetime(2026, 9, 1, tzinfo=UTC), datetime(2026, 10, 3, tzinfo=UTC)
    )
    assert len(bars) == 5  # the incomplete 2026-10-01 candle is excluded
    assert [b.exchange_ts for b in bars] == sorted(b.exchange_ts for b in bars)
    assert all(isinstance(b.close, D) and b.low <= b.close <= b.high for b in bars)
    with pytest.raises(NotSupportedError):
        await adapter.history(inst, Timeframe.S1, datetime(2026, 9, 1, tzinfo=UTC), NOW)


async def test_quotes_use_best_bid_and_ask() -> None:
    adapter, _ = await make()
    inst = (await adapter.instrument_master())[0].instrument
    quote = await anext(adapter.stream_quotes([inst]))
    assert (
        quote.bid == D("1.08500")
        and quote.ask == D("1.08510")
        and quote.instrument_key == "FOREX:EUR/USD"
    )


async def test_health_reports_failures_instead_of_raising() -> None:
    adapter, fake = await make()
    assert (await adapter.health()).ok
    fake.fail_next = [httpx.ConnectError("down")]
    assert not (await adapter.health()).ok
