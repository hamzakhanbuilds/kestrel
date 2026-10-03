from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from ccxt.base import errors as E

from bot.brokers.base import (
    AmbiguousError,
    AuthError,
    NotSupportedError,
    OrderChanges,
    OrderRejectedError,
    RateLimitError,
    TransientError,
)
from bot.brokers.ccxt import CcxtAdapter
from bot.brokers.ccxt import mapping as m
from bot.brokers.ccxt.adapter import _map_error
from bot.core.clock import FixedClock
from bot.core.enums import Mode, OrderStatus, OrderType, Side, Timeframe, TimeInForce
from bot.core.ids import new_client_order_id
from bot.core.orders import OrderRequest
from tests.brokers.fakes.ccxt import FakeCcxtExchange

NOW = datetime(2026, 10, 1, 15, 0, tzinfo=UTC)


async def make(
    *, symbols: list[str] | None = None, **kw: Any
) -> tuple[CcxtAdapter, FakeCcxtExchange]:
    fake = FakeCcxtExchange()
    adapter = CcxtAdapter(
        "fakex", exchange=fake, paper=True, clock=FixedClock(NOW),
        symbols=["BTC/USDT"] if symbols is None else symbols, poll_seconds=0.001, **kw,
    )  # fmt: skip
    await adapter.connect()
    return adapter, fake


async def request(adapter: CcxtAdapter, **over: Any) -> OrderRequest:
    spec = next(s for s in await adapter.instrument_master() if s.key == "CRYPTO:BTC/USDT")
    base: dict[str, Any] = {
        "client_order_id": new_client_order_id(Mode.PAPER), "mode": Mode.PAPER,
        "instrument": spec.instrument, "side": Side.BUY, "order_type": OrderType.LIMIT,
        "quantity": D("0.01"), "limit_price": D("42000.00"), "time_in_force": TimeInForce.GTC,
        "strategy_id": "t", "strategy_version": "1", "created_at": NOW,
    }  # fmt: skip
    base.update(over)
    return OrderRequest(**base)


def oid(ack: Any) -> str:
    assert ack.broker_order_id
    return str(ack.broker_order_id)


# ------------------------------------------------------------------ error mapping
@pytest.mark.parametrize(
    ("exc", "mutating", "expected"),
    [
        (E.AuthenticationError("bad key"), True, AuthError),
        (E.PermissionDenied("ip"), False, AuthError),
        (E.AccountSuspended("x"), True, AuthError),
        (E.RateLimitExceeded("429"), True, RateLimitError),
        (E.DDoSProtection("418"), True, RateLimitError),
        (E.InsufficientFunds("no"), True, OrderRejectedError),
        (E.InvalidOrder("bad"), True, OrderRejectedError),
        (E.BadSymbol("sym"), True, OrderRejectedError),
        (E.OrderNotFound("gone"), True, OrderRejectedError),
        (E.DuplicateOrderId("dup"), True, OrderRejectedError),
        (E.NotSupported("no"), True, NotSupportedError),
        (E.RequestTimeout("t"), True, AmbiguousError),
        (E.NetworkError("n"), True, AmbiguousError),
        (E.ExchangeNotAvailable("5xx"), True, AmbiguousError),
        (E.OnMaintenance("m"), True, AmbiguousError),
        (E.BadResponse("junk"), True, AmbiguousError),
        (E.RequestTimeout("t"), False, TransientError),
        (E.NetworkError("n"), False, TransientError),
    ],
)
def test_error_taxonomy(exc: Exception, mutating: bool, expected: type[Exception]) -> None:
    assert type(_map_error(exc, mutating=mutating)) is expected


def test_duplicate_and_not_found_codes_survive() -> None:
    assert _map_error(E.DuplicateOrderId("x"), mutating=True).code == "DUPLICATE"  # type: ignore[attr-defined]
    assert _map_error(E.OrderNotFound("x"), mutating=True).code == "NOT_FOUND"  # type: ignore[attr-defined]


# ------------------------------------------------------------------ construction
async def test_real_exchange_is_configured_safely() -> None:
    adapter = CcxtAdapter("binance", api_key="k", paper=True)
    ex = adapter._make_exchange()  # noqa: SLF001
    try:
        assert ex.number is str  # decimal text, never float
        assert ex.enableRateLimit is True
        assert "testnet" in str(ex.urls["api"]["public"])  # sandbox mode is on
    finally:
        await ex.close()


async def test_exchange_without_a_sandbox_cannot_be_used_for_paper() -> None:
    with pytest.raises(NotSupportedError, match="no sandbox"):
        CcxtAdapter("kraken", paper=True)._make_exchange()  # noqa: SLF001


async def test_refuses_to_connect_with_the_rate_limiter_off() -> None:
    fake = FakeCcxtExchange()
    fake.enableRateLimit = False
    with pytest.raises(Exception, match="rate limiter disabled"):
        await CcxtAdapter("fakex", exchange=fake, clock=FixedClock(NOW)).connect()


async def test_bad_credentials_fail_the_connect_with_auth_error() -> None:
    fake = FakeCcxtExchange()
    fake.credentials_ok = False
    with pytest.raises(AuthError):
        await CcxtAdapter("fakex", exchange=fake, clock=FixedClock(NOW)).connect()


async def test_live_flag_is_explicit() -> None:
    assert CcxtAdapter("fakex", exchange=FakeCcxtExchange()).paper is True  # default
    live = CcxtAdapter("fakex", exchange=FakeCcxtExchange(), paper=False)
    assert live.paper is False
    from bot.core.enums import Capability

    assert Capability.PAPER not in live.capabilities


# ------------------------------------------------------------------ instrument master
async def test_master_keeps_only_describable_spot_markets() -> None:
    adapter, _ = await make()
    specs = {s.key: s for s in await adapter.instrument_master()}
    assert set(specs) == {"CRYPTO:BTC/USDT", "CRYPTO:ETH/USDT", "CRYPTO:DUST/USDT"}
    btc = specs["CRYPTO:BTC/USDT"]
    assert btc.lot_size == D("0.0001") and btc.min_quantity == D("0.0001")
    assert btc.tick_table is not None and btc.tick_table.tick_for(D(60000)) == D("0.01")
    assert not btc.allows_short and btc.instrument.currency == "USDT"


def test_precision_modes() -> None:
    row = m.__dict__["spec_from_market"]
    base = {"spot": True, "symbol": "A/USDT", "base": "A", "quote": "USDT", "id": "AUSDT",
            "precision": {"price": 2, "amount": 4}, "limits": {}}  # fmt: skip
    places = row(base, m.DECIMAL_PLACES, None)
    assert places is not None and places.lot_size == D("0.0001")
    assert places.tick_table.tick_for(D(10)) == D("0.01")  # type: ignore[union-attr]
    assert (
        row(base, m.SIGNIFICANT_DIGITS, None) is None
    )  # cannot be expressed: skipped, not guessed
    assert row({**base, "precision": {"price": None, "amount": "1"}}, m.TICK_SIZE, None) is None


# ------------------------------------------------------------------ orders
async def test_numbers_reach_the_exchange_as_exact_text() -> None:
    adapter, fake = await make()
    req = await request(adapter, quantity=D("0.0123"), limit_price=D("41999.99"))
    await adapter.place_order(req)  # the fake raises if it receives a float
    order = next(iter(fake.orders.values()))
    assert order["amount"] == D("0.0123") and order["price"] == D("41999.99")


async def test_ack_status_and_client_ref() -> None:
    adapter, fake = await make()
    req = await request(adapter)
    ack = await adapter.place_order(req)
    assert ack.status is OrderStatus.ACKNOWLEDGED and oid(ack)
    assert fake.orders[oid(ack)]["clientOrderId"] == adapter.client_ref(req.client_order_id)
    found = await adapter.order_status(req.client_order_id)
    assert found is not None and found.client_ref == adapter.client_ref(req.client_order_id)


async def test_timeout_after_accept_is_ambiguous_and_status_finds_the_order() -> None:
    adapter, fake = await make()
    fake.accept_then_fail = E.RequestTimeout("read timed out")
    req = await request(adapter)
    with pytest.raises(AmbiguousError):
        await adapter.place_order(req)
    found = await adapter.order_status(req.client_order_id)
    assert found is not None and found.status is OrderStatus.ACKNOWLEDGED
    assert len(fake.orders) == 1  # never resent


async def test_nothing_sent_means_the_failure_is_not_ambiguous_for_reads() -> None:
    adapter, fake = await make()
    fake.fail_next = [E.NetworkError("dns")]
    fake.fail_only = "fetch_balance"
    with pytest.raises(TransientError):
        await adapter.account_summary()


async def test_duplicate_guard_blocks_a_second_send() -> None:
    adapter, fake = await make()
    req = await request(adapter)
    await adapter.place_order(req)
    with pytest.raises(OrderRejectedError) as info:
        await adapter.place_order(req)
    assert info.value.code == "DUPLICATE"
    assert len(fake.orders) == 1


async def test_exchange_side_duplicate_is_also_a_rejection() -> None:
    adapter, fake = await make(guard_duplicates=False)
    req = await request(adapter)
    await adapter.place_order(req)
    with pytest.raises(OrderRejectedError) as info:
        await adapter.place_order(req)
    assert info.value.code == "DUPLICATE" and len(fake.orders) == 1


async def test_insufficient_funds_is_a_rejection() -> None:
    adapter, _ = await make()
    with pytest.raises(OrderRejectedError):
        await adapter.place_order(await request(adapter, quantity=D(5), limit_price=D("60000")))


async def test_unknown_symbol_is_rejected_before_any_call() -> None:
    adapter, fake = await make()
    req = await request(adapter)
    bad = req.model_copy(
        update={"instrument": req.instrument.model_copy(update={"symbol": "NOPE/USDT"})}
    )
    with pytest.raises(OrderRejectedError, match="instrument master"):
        await adapter.place_order(bad)
    assert not fake.orders


async def test_stop_orders_use_trigger_price_and_market_has_no_tif() -> None:
    adapter, fake = await make()
    stop = await request(adapter, order_type=OrderType.STOP, side=Side.SELL, limit_price=None,
                         stop_price=D("55000"))  # fmt: skip
    await adapter.place_order(stop)
    stop_order = next(iter(fake.orders.values()))
    assert stop_order["type"] == "market" and stop_order["triggerPrice"] == D("55000")
    assert stop_order["timeInForce"] is None
    stop_limit = await request(adapter, order_type=OrderType.STOP_LIMIT, side=Side.SELL,
                               limit_price=D("54900"), stop_price=D("55000"))  # fmt: skip
    ack = await adapter.place_order(stop_limit)
    assert fake.orders[oid(ack)]["type"] == "limit"
    assert (
        await adapter.order_status(stop_limit.client_order_id)
    ).order_type is OrderType.STOP_LIMIT  # type: ignore[union-attr]


async def test_unsupported_order_shapes_are_refused() -> None:
    adapter, fake = await make()
    with pytest.raises(NotSupportedError):
        await adapter.place_order(await request(adapter, order_type=OrderType.TRAILING_STOP,
                                                limit_price=None, trail_amount=D(100)))  # fmt: skip
    with pytest.raises(OrderRejectedError, match="not supported"):
        await adapter.place_order(await request(adapter, time_in_force=TimeInForce.GTD,
                                                expire_at=NOW + timedelta(days=1)))  # fmt: skip
    assert not fake.orders


async def test_day_orders_are_sent_as_gtc() -> None:
    adapter, fake = await make()
    await adapter.place_order(await request(adapter, time_in_force=TimeInForce.DAY))
    assert next(iter(fake.orders.values()))["timeInForce"] == "GTC"


async def test_modify_follows_the_new_order_id_and_keeps_the_client_ref() -> None:
    adapter, fake = await make()
    req = await request(adapter)
    ack = await adapter.place_order(req)
    new = await adapter.modify_order(oid(ack), OrderChanges(limit_price=D("41999.00")))
    assert oid(new) != oid(ack)
    assert new.client_order_id == adapter.client_ref(req.client_order_id)
    assert fake.orders[oid(ack)]["status"] == "canceled"
    with pytest.raises(NotSupportedError):
        await adapter.modify_order(oid(new), OrderChanges(order_type=OrderType.MARKET))
    fake.has["editOrder"] = False
    with pytest.raises(NotSupportedError):
        await adapter.modify_order(oid(new), OrderChanges(limit_price=D("1")))


async def test_cancel_and_cancel_of_a_missing_order() -> None:
    adapter, _ = await make()
    ack = await adapter.place_order(await request(adapter))
    await adapter.cancel_order(oid(ack))
    with pytest.raises(OrderRejectedError) as info:
        await adapter.cancel_order(oid(ack))
    assert info.value.code == "NOT_FOUND"


async def test_partial_status_mapping() -> None:
    row = {"id": "1", "symbol": "BTC/USDT", "type": "limit", "side": "buy", "amount": "1", "filled": "0.4",
           "status": "open", "price": "10", "average": "10", "timestamp": 1_790_866_800_000}  # fmt: skip
    order = m.to_broker_order(row, now=NOW)
    assert order.status is OrderStatus.PARTIALLY_FILLED and order.filled_quantity == D("0.4")
    assert (
        m.to_broker_order({**row, "status": "closed", "filled": "1"}, now=NOW).status
        is OrderStatus.FILLED
    )
    assert m.to_broker_order({**row, "status": "canceled"}, now=NOW).status is OrderStatus.CANCELLED
    assert m.to_broker_order({**row, "status": "expired"}, now=NOW).status is OrderStatus.EXPIRED
    assert m.to_broker_order({**row, "status": "weird"}, now=NOW).status is OrderStatus.UNKNOWN
    with pytest.raises(ValueError, match="amount"):
        m.to_broker_order({**row, "amount": None}, now=NOW)


# ------------------------------------------------------------------ status lookups fail closed
async def test_order_status_is_ambiguous_when_it_cannot_know_where_to_look() -> None:
    adapter, _ = await make(symbols=[])
    with pytest.raises(AmbiguousError, match="which market"):
        await adapter.order_status(new_client_order_id(Mode.PAPER))


async def test_order_status_after_a_restart_uses_configured_symbols() -> None:
    adapter, fake = await make()
    req = await request(adapter)
    await adapter.place_order(req)
    fresh = CcxtAdapter("fakex", exchange=fake, clock=FixedClock(NOW), symbols=["BTC/USDT"])
    await fresh.connect()  # no memory of the order
    found = await fresh.order_status(req.client_order_id)
    assert found is not None
    assert await fresh.order_status(new_client_order_id(Mode.PAPER)) is None  # searched, not found


async def test_closed_orders_are_found_too() -> None:
    adapter, _ = await make()
    req = await request(adapter, limit_price=D("62000"))  # marketable: fills at once
    ack = await adapter.place_order(req)
    assert ack.status is OrderStatus.FILLED
    status = await adapter.order_status(req.client_order_id)
    assert (
        status is not None
        and status.status is OrderStatus.FILLED
        and status.avg_fill_price == D("60001.00")
    )


# ------------------------------------------------------------------ account
async def test_equity_values_holdings_and_leaves_out_unpriced_assets() -> None:
    adapter, fake = await make()
    fake.balances["WEIRD"] = D(
        1000
    )  # no market: not valued (equity is understated, never overstated)
    summary = await adapter.account_summary()
    assert summary.equity.currency == "USDT"
    # 50000 USDT + 0.5 BTC at the 60000.50 mid
    assert summary.equity.amount == D("50000") + D("0.5") * D("60000.50")
    assert summary.cash.amount == D("50000") and summary.margin_used.amount == 0


async def test_positions_are_holdings_without_dust_or_quote_currency() -> None:
    adapter, _ = await make()
    positions = await adapter.positions()
    assert [p.instrument.symbol for p in positions] == ["BTC/USDT"]  # no USDT, no DUST
    p = positions[0]
    assert p.quantity == D("0.5") and p.avg_price == p.mark_price and p.unrealized_pnl is None


async def test_health_reports_maintenance() -> None:
    adapter, fake = await make()
    assert (await adapter.health()).ok
    fake.status = {"status": "maintenance"}
    health = await adapter.health()
    assert not health.ok and health.restart_window
    fake.fail_next, fake.fail_only = [E.RequestTimeout("t")], "fetch_time"
    assert not (await adapter.health()).ok


# ------------------------------------------------------------------ fills and data
async def test_fills_carry_fees_and_our_client_id() -> None:
    adapter, _ = await make()
    req = await request(adapter, limit_price=D("62000"))
    await adapter.place_order(req)
    fills = await adapter.executions_since(NOW - timedelta(hours=1))
    assert len(fills) == 1
    f = fills[0]
    assert f.client_order_id == adapter.client_ref(req.client_order_id)
    assert f.quantity == D("0.01") and f.price == D("60001.00") and f.side is Side.BUY
    assert f.fees is not None and f.fees.currency == "USDT" and f.fees.amount > 0


async def test_stream_fills_yields_each_fill_once() -> None:
    adapter, _ = await make()
    await adapter.place_order(await request(adapter, limit_price=D("62000")))
    seen = []
    async for fill in adapter.stream_fills():
        seen.append(fill)
        if len(seen) == 1:
            await adapter.place_order(await request(adapter, limit_price=D("62000")))
        if len(seen) == 2:
            break
    assert len({f.fill_id for f in seen}) == 2


async def test_history_is_ordered_and_excludes_incomplete_bars() -> None:
    adapter, fake = await make()
    inst = (await adapter.instrument_master())[0].instrument
    start = datetime(2026, 9, 20, tzinfo=UTC)
    bars = await adapter.history(inst, Timeframe.D1, start, NOW + timedelta(days=30))
    assert bars and [b.exchange_ts for b in bars] == sorted(b.exchange_ts for b in bars)
    assert all(b.end_ts <= NOW for b in bars)  # nothing from the unfinished/future bars
    assert all(isinstance(b.close, D) and b.low <= b.close <= b.high for b in bars)
    with pytest.raises(NotSupportedError):
        await adapter.history(inst, Timeframe.MN1, start, NOW)
    assert fake.calls


async def test_quotes_stream() -> None:
    adapter, _ = await make()
    inst = (await adapter.instrument_master())[0].instrument
    async for quote in adapter.stream_quotes([inst]):
        assert quote.bid == D("60000.00") and quote.ask == D("60001.00")
        break


async def test_calls_before_connect_fail_as_not_sent() -> None:
    adapter = CcxtAdapter("fakex", exchange=FakeCcxtExchange(), clock=FixedClock(NOW))
    with pytest.raises(TransientError):
        await adapter.account_summary()
    await adapter.aclose()


async def test_withdrawal_permission_is_read_where_the_venue_exposes_it() -> None:
    adapter, ex = await make()
    assert await adapter.withdrawals_disabled() is None  # not a Binance venue: cannot be checked
    adapter.exchange_id = "binance"
    answers: list[object] = [
        {"enableWithdrawals": False},
        {"enableWithdrawals": True},
        {"enableWithdrawals": "false"},
        {},
        ["odd"],
    ]

    async def restrictions() -> object:
        return answers.pop(0)

    ex.sapiGetAccountApiRestrictions = restrictions  # type: ignore[attr-defined]
    assert await adapter.withdrawals_disabled() is True
    assert await adapter.withdrawals_disabled() is False
    assert await adapter.withdrawals_disabled() is True
    assert await adapter.withdrawals_disabled() is None  # field missing: unknown, never "safe"
    assert await adapter.withdrawals_disabled() is None
