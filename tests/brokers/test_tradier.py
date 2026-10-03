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
    OrderChanges,
    OrderRejectedError,
    RateLimitError,
    TransientError,
)
from bot.brokers.ratelimit import RateLimiter, RateSpec
from bot.brokers.tradier import TradierAdapter
from bot.brokers.tradier.adapter import as_list
from bot.core.clock import FixedClock
from bot.core.enums import Mode, OrderStatus, OrderType, Side, Timeframe, TimeInForce
from bot.core.ids import new_client_order_id
from bot.core.orders import OrderRequest
from bot.core.secrets import Secret
from tests.brokers.fakes.tradier import ACCOUNT, TOKEN, FakeTradier

NOW = datetime(2026, 10, 1, 15, 0, tzinfo=UTC)
FAST = RateLimiter({"default": RateSpec(D(10_000), 10_000), "orders": RateSpec(D(10_000), 10_000)})


async def make(
    token: str = TOKEN, symbols: tuple[str, ...] = ("AAPL", "SPY")
) -> tuple[TradierAdapter, FakeTradier]:
    fake = FakeTradier()
    adapter = TradierAdapter(
        ACCOUNT,
        Secret(token),
        symbols=symbols,
        transport=fake.transport,
        clock=FixedClock(NOW),
        limiter=FAST,
        poll_seconds=0.001,
    )
    await adapter.connect()
    return adapter, fake


async def request(adapter: TradierAdapter, **over: Any) -> OrderRequest:
    spec = next(s for s in await adapter.instrument_master() if s.key == "XNAS:AAPL")
    base: dict[str, Any] = {
        "client_order_id": new_client_order_id(Mode.PAPER),
        "mode": Mode.PAPER,
        "instrument": spec.instrument,
        "side": Side.BUY,
        "order_type": OrderType.LIMIT,
        "quantity": D(10),
        "limit_price": D("150.00"),
        "time_in_force": TimeInForce.DAY,
        "strategy_id": "t",
        "strategy_version": "1",
        "created_at": NOW,
    }
    base.update(over)
    return OrderRequest(**base)


def test_the_single_object_list_or_null_collapsing_is_handled() -> None:
    assert as_list(None) == [] and as_list("null") == [] and as_list({"a": 1}) == [{"a": 1}]
    assert as_list([{"a": 1}, {"a": 2}]) == [{"a": 1}, {"a": 2}]


async def test_bad_token_is_an_auth_error() -> None:
    with pytest.raises(AuthError):
        await make(token="wrong")


async def test_master_keeps_supported_us_listings_and_flags_shorting_from_etb() -> None:
    adapter, _ = await make(symbols=("AAPL", "SPY", "OTC", "XYZW", "NOPE"))
    specs = {s.key: s for s in await adapter.instrument_master()}
    assert set(specs) == {
        "XNAS:AAPL",
        "ARCX:SPY",
    }  # OTC venue and an option are skipped; unknown symbol unmatched
    assert specs["XNAS:AAPL"].allows_short and not specs["ARCX:SPY"].allows_short
    assert specs["ARCX:SPY"].instrument.asset_class.value == "ETF"


async def test_account_summary() -> None:
    adapter, _ = await make()
    s = await adapter.account_summary()
    assert s.equity.amount == D("100050.25") and s.cash.amount == D("60000.5")
    assert s.buying_power is not None and s.buying_power.amount == D(120000)


async def test_place_sends_the_tag_and_exact_decimal_prices() -> None:
    adapter, fake = await make()
    req = await request(adapter, limit_price=D("150.05"))
    ack = await adapter.place_order(req)
    assert ack.broker_order_id and ack.status is OrderStatus.ACKNOWLEDGED
    form = fake.bodies[-1]
    assert (
        form["tag"] == req.client_order_id
        and form["price"] == "150.05"
        and form["quantity"] == "10"
    )
    assert form["class"] == "equity" and form["duration"] == "day" and form["side"] == "buy"
    found = await adapter.order_status(req.client_order_id)
    assert (
        found is not None
        and found.client_ref == req.client_order_id
        and found.status is OrderStatus.ACKNOWLEDGED
    )


async def test_the_side_says_whether_a_short_is_opened_or_closed() -> None:
    adapter, fake = await make()
    await adapter.place_order(await request(adapter, side=Side.SELL, limit_price=D("250")))
    assert fake.bodies[-1]["side"] == "sell_short"  # nothing held: a short sale
    fake.positions["AAPL"] = {"qty": D(-10), "avg": D(190)}
    await adapter.place_order(await request(adapter, side=Side.BUY, limit_price=D("150")))
    assert fake.bodies[-1]["side"] == "buy_to_cover"
    fake.positions["AAPL"] = {"qty": D(10), "avg": D(190)}
    await adapter.place_order(
        await request(adapter, side=Side.SELL, limit_price=D("250"), reduce_only=True)
    )
    assert fake.bodies[-1]["side"] == "sell"


async def test_unsupported_shapes_are_refused_before_any_order_call() -> None:
    adapter, fake = await make()
    reqs = [
        await request(adapter, quantity=D("1.5")),
        await request(adapter, time_in_force=TimeInForce.IOC),
        await request(
            adapter, order_type=OrderType.TRAILING_STOP, limit_price=None, trail_amount=D(1)
        ),
    ]
    before = len(fake.calls)
    for r in reqs:
        with pytest.raises(OrderRejectedError):
            await adapter.place_order(r)
    assert len(fake.calls) == before


async def test_duplicate_client_id_is_refused_by_the_guard() -> None:
    adapter, fake = await make()
    req = await request(adapter)
    await adapter.place_order(req)
    with pytest.raises(OrderRejectedError) as info:
        await adapter.place_order(req)
    assert info.value.code == "DUPLICATE" and len(fake.orders) == 1


async def test_timeout_after_accept_is_ambiguous_and_status_finds_it() -> None:
    adapter, fake = await make()
    fake.accept_then_drop = True
    req = await request(adapter)
    with pytest.raises(AmbiguousError):
        await adapter.place_order(req)
    assert (await adapter.order_status(req.client_order_id)) is not None and len(fake.orders) == 1


async def test_server_error_on_submit_is_ambiguous_and_429_is_a_rate_limit() -> None:
    adapter, fake = await make()
    fake.fail_next, fake.fail_only = [httpx.Response(503, text="down")], "POST"
    with pytest.raises(AmbiguousError):
        await adapter.place_order(await request(adapter))
    fake.fail_next, fake.fail_only = [httpx.Response(429, headers={"Retry-After": "3"})], "GET"
    with pytest.raises(RateLimitError):
        await adapter.account_summary()


async def test_marketable_order_fills_and_derives_one_fill() -> None:
    adapter, fake = await make()
    req = await request(adapter, limit_price=D("190"))
    await adapter.place_order(req)
    status = await adapter.order_status(req.client_order_id)
    assert (
        status is not None
        and status.status is OrderStatus.FILLED
        and status.avg_fill_price == D("189.35")
    )
    fills = await adapter.executions_since(NOW)
    assert len(fills) == 1 and fills[0].quantity == 10 and fills[0].price == D("189.35")
    assert fills[0].client_order_id == req.client_order_id and fills[0].side is Side.BUY
    assert await adapter.executions_since(NOW) == []  # reported once
    positions = await adapter.positions()
    assert [(p.instrument.key, p.quantity) for p in positions] == [("XNAS:AAPL", D(10))]
    assert fake.positions["AAPL"]["qty"] == 10


async def test_partial_fills_are_reported_as_deltas() -> None:
    adapter, fake = await make()
    fake.partial = True
    req = await request(adapter, limit_price=D("190"))
    ack = await adapter.place_order(req)
    first = await adapter.executions_since(NOW)
    assert [f.quantity for f in first] == [5]
    fake.finish_partial(ack.broker_order_id or "")
    second = await adapter.executions_since(NOW)
    assert [f.quantity for f in second] == [5] and first[0].fill_id != second[0].fill_id
    status = await adapter.order_status(req.client_order_id)
    assert (
        status is not None and status.status is OrderStatus.FILLED and status.filled_quantity == 10
    )


async def test_modify_changes_price_but_not_quantity_and_cancel_works() -> None:
    adapter, fake = await make()
    req = await request(adapter)
    ack = await adapter.place_order(req)
    modified = await adapter.modify_order(
        ack.broker_order_id or "", OrderChanges(limit_price=D("149.00"))
    )
    assert modified.broker_order_id == ack.broker_order_id
    status = await adapter.order_status(req.client_order_id)
    assert status is not None and status.limit_price == D("149.00")
    with pytest.raises(OrderRejectedError):
        await adapter.modify_order(ack.broker_order_id or "", OrderChanges(quantity=D(5)))
    await adapter.cancel_order(ack.broker_order_id or "")
    done = await adapter.order_status(req.client_order_id)
    assert done is not None and done.status is OrderStatus.CANCELLED
    with pytest.raises(OrderRejectedError):
        await adapter.cancel_order(ack.broker_order_id or "")
    assert len(await adapter.open_orders()) == 0 and fake.orders


async def test_a_single_open_order_and_many_open_orders_both_parse() -> None:
    adapter, _ = await make()
    assert await adapter.open_orders() == []
    await adapter.place_order(await request(adapter))
    assert len(await adapter.open_orders()) == 1
    await adapter.place_order(await request(adapter, limit_price=D("149")))
    assert len(await adapter.open_orders()) == 2


async def test_quotes_history_and_calls_before_connect() -> None:
    adapter, _ = await make()
    inst = (await adapter.instrument_master())[0].instrument
    q = await anext(adapter.stream_quotes([inst]))
    assert q.bid == D("189.30") and q.ask == D("189.35")
    bars = await adapter.history(inst, Timeframe.D1, datetime(2026, 9, 1, tzinfo=UTC), NOW)
    assert len(bars) == 4 and bars == sorted(bars, key=lambda b: b.exchange_ts)
    with pytest.raises(AdapterError):
        await adapter.history(inst, Timeframe.M5, datetime(2026, 9, 1, tzinfo=UTC), NOW)
    fresh = TradierAdapter(ACCOUNT, Secret(TOKEN), transport=FakeTradier().transport)
    with pytest.raises(TransientError):
        await fresh.positions()
    await fresh.aclose()


async def test_live_adapter_loses_paper_capability() -> None:
    from bot.core.enums import Capability

    live = TradierAdapter(ACCOUNT, Secret(TOKEN), paper=False)
    assert Capability.PAPER not in live.capabilities and not live.paper
    await live.aclose()
