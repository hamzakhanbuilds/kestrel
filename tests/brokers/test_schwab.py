from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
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
from bot.brokers.schwab import SchwabAdapter
from bot.brokers.schwab.adapter import SETTLE_WINDOW, order_id_from_location, status_for
from bot.core.clock import FixedClock
from bot.core.dataio import parse_json
from bot.core.enums import (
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
from tests.brokers.fakes.schwab import HASH, NUMBER, TOKEN, FakeSchwab

NOW = datetime(2026, 10, 1, 14, 0, tzinfo=UTC)
FAST = RateLimiter({"default": RateSpec(D(10_000), 10_000), "orders": RateSpec(D(10_000), 10_000)})


def build(
    fake: FakeSchwab, state: Path, clock: FixedClock | None = None, **over: Any
) -> SchwabAdapter:
    kw: dict[str, Any] = {
        "token_expires_at": NOW + timedelta(minutes=25),
        "refresh_token_expires_at": NOW + timedelta(days=6),
        "symbols": {"AAPL": "XNAS"},
        "account_number": NUMBER,
        "state_file": state,
        "transport": fake.transport,
        "clock": clock or FixedClock(NOW),
        "limiter": FAST,
        "poll_seconds": 0.001,
    }
    kw.update(over)
    return SchwabAdapter(Secret(TOKEN), **kw)


async def make(tmp_path: Path, **over: Any) -> tuple[SchwabAdapter, FakeSchwab, FixedClock]:
    fake, clock = FakeSchwab(), FixedClock(NOW)
    adapter = build(fake, tmp_path / "state.json", clock, **over)
    await adapter.connect()
    return adapter, fake, clock


async def request(adapter: SchwabAdapter, **over: Any) -> OrderRequest:
    spec = next(iter(await adapter.instrument_master()))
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


def wire(req: OrderRequest, instruction: str = "BUY") -> dict[str, Any]:
    return {
        "session": "NORMAL",
        "duration": "DAY",
        "orderType": "LIMIT",
        "orderStrategyType": "SINGLE",
        "price": format(req.limit_price, "f"),
        "orderLegCollection": [
            {
                "instruction": instruction,
                "quantity": int(req.quantity),
                "instrument": {"symbol": "AAPL", "assetType": "EQUITY"},
            }
        ],
    }


async def test_account_selection_session_and_token_rules(tmp_path: Path) -> None:
    adapter, fake, _ = await make(tmp_path)
    assert (await adapter.account_summary()).account_id == NUMBER
    assert ("GET", f"/trader/v1/accounts/{HASH}") in fake.calls
    health = await adapter.health()
    assert (
        health.ok
        and health.session_expires_at == NOW + timedelta(days=6)
        and "refresh token" in health.detail
    )
    with pytest.raises(AuthError, match="expired"):
        await build(
            FakeSchwab(), tmp_path / "a.json", token_expires_at=NOW - timedelta(seconds=1)
        ).connect()
    with pytest.raises(AuthError):
        await SchwabAdapter(
            Secret("wrong"),
            token_expires_at=NOW + timedelta(minutes=5),
            symbols={"AAPL": "XNAS"},
            state_file=tmp_path / "b.json",
            transport=FakeSchwab().transport,
            clock=FixedClock(NOW),
            limiter=FAST,
        ).connect()
    several = build(FakeSchwab(), tmp_path / "d.json", account_number=None)
    with pytest.raises(AuthError, match="pass account_number"):
        await several.connect()
    wrong = build(FakeSchwab(), tmp_path / "c.json", account_number="00000000")
    with pytest.raises(AuthError, match="not linked"):
        await wrong.connect()
    adapter.update_token(Secret(TOKEN), NOW + timedelta(minutes=30), NOW + timedelta(days=7))
    assert adapter.session_expires_at == NOW + timedelta(days=7)


async def test_symbols_define_the_master(tmp_path: Path) -> None:
    adapter, _, _ = await make(tmp_path)
    (spec,) = await adapter.instrument_master()
    assert spec.key == "XNAS:AAPL" and spec.allows_short and spec.tokens["schwab"] == "AAPL"


def test_location_header_parsing() -> None:
    assert (
        order_id_from_location("https://api.schwabapi.com/trader/v1/accounts/H/orders/12345")
        == "12345"
    )
    assert (
        order_id_from_location(None) is None
        and order_id_from_location("https://x/y/notanumber") is None
    )


async def test_place_order_body_location_header_and_write_ahead_state(tmp_path: Path) -> None:
    adapter, fake, _ = await make(tmp_path)
    req = await request(adapter, limit_price=D("180.05"))
    ack = await adapter.place_order(req)
    sent = fake.orders[int(ack.broker_order_id or "0")]["_bag"]
    assert (
        sent["session"] == "NORMAL"
        and sent["duration"] == "DAY"
        and sent["orderType"] == "LIMIT"
        and sent["price"] == "180.05"
    )
    assert sent["orderStrategyType"] == "SINGLE"
    assert sent["orderLegCollection"] == [
        {
            "instruction": "BUY",
            "quantity": 10,
            "instrument": {"symbol": "AAPL", "assetType": "EQUITY"},
        }
    ]
    ref = adapter.client_ref(req.client_order_id)
    state = parse_json((tmp_path / "state.json").read_text())
    assert state[ref]["order_no"] == ack.broker_order_id and state[ref]["side"] == "BUY"
    found = await adapter.order_status(req.client_order_id)
    assert (
        found is not None
        and found.client_ref == ref
        and found.status is OrderStatus.ACKNOWLEDGED
        and found.limit_price == D("180.05")
    )
    assert await adapter.order_status(new_client_order_id(Mode.PAPER)) is None


async def test_instruction_distinguishes_open_close_short_and_cover(tmp_path: Path) -> None:
    adapter, fake, _ = await make(tmp_path)
    await adapter.place_order(
        await request(adapter, side=Side.SELL, limit_price=D("188"))
    )  # flat -> short
    assert fake.orders[3000001]["_bag"]["orderLegCollection"][0]["instruction"] == "SELL_SHORT"
    assert [p.quantity for p in await adapter.positions()] == [D(-10)]
    await adapter.place_order(
        await request(adapter, side=Side.BUY, limit_price=D("191"))
    )  # short -> cover
    assert fake.orders[3000002]["_bag"]["orderLegCollection"][0]["instruction"] == "BUY_TO_COVER"
    await adapter.place_order(
        await request(adapter, side=Side.BUY, limit_price=D("191"))
    )  # flat -> long
    await adapter.place_order(
        await request(adapter, side=Side.SELL, limit_price=D("188"))
    )  # long -> sell
    assert fake.orders[3000004]["_bag"]["orderLegCollection"][0]["instruction"] == "SELL"


async def test_stop_orders_and_unsupported_shapes(tmp_path: Path) -> None:
    adapter, fake, _ = await make(tmp_path)
    stop = await adapter.place_order(
        await request(
            adapter,
            order_type=OrderType.STOP,
            side=Side.SELL,
            limit_price=None,
            stop_price=D("170"),
            time_in_force=TimeInForce.GTC,
        )
    )
    bag = fake.orders[int(stop.broker_order_id or "0")]["_bag"]
    assert (
        bag["orderType"] == "STOP"
        and bag["stopPrice"] == "170"
        and bag["duration"] == "GOOD_TILL_CANCEL"
        and "price" not in bag
    )
    before = len([c for c in fake.calls if c == ("POST", f"/trader/v1/accounts/{HASH}/orders")])
    for r in [
        await request(adapter, time_in_force=TimeInForce.IOC),
        await request(adapter, quantity=D("1.5")),
        await request(
            adapter, order_type=OrderType.TRAILING_STOP, limit_price=None, trail_amount=D(5)
        ),
    ]:
        with pytest.raises(OrderRejectedError):
            await adapter.place_order(r)
    assert (
        len([c for c in fake.calls if c == ("POST", f"/trader/v1/accounts/{HASH}/orders")])
        == before
    )


async def test_lost_response_is_matched_to_exactly_one_order_and_blocks_a_resend(
    tmp_path: Path,
) -> None:
    adapter, fake, _ = await make(tmp_path)
    req = await request(adapter, limit_price=D("179"))
    fake.accept_then_drop = True
    with pytest.raises(AmbiguousError):
        await adapter.place_order(req)
    assert len(fake.orders) == 1
    found = await adapter.order_status(req.client_order_id)
    assert found is not None and found.client_ref == adapter.client_ref(req.client_order_id)
    with pytest.raises(OrderRejectedError) as dup:
        await adapter.place_order(req)
    assert dup.value.code == "DUPLICATE" and len(fake.orders) == 1


async def test_unsettled_absence_and_identical_candidates_stay_ambiguous(tmp_path: Path) -> None:
    adapter, fake, clock = await make(tmp_path)
    req = await request(adapter, limit_price=D("178"))
    fake.fail_next, fake.fail_only = [httpx.ReadTimeout("lost")], "POST"
    with pytest.raises(AmbiguousError):
        await adapter.place_order(req)
    with pytest.raises(AmbiguousError, match="settle"):
        await adapter.order_status(req.client_order_id)
    clock.advance(SETTLE_WINDOW + timedelta(seconds=1))
    assert await adapter.order_status(req.client_order_id) is None
    clock.set(NOW)
    other = await request(adapter, limit_price=D("177"))
    fake.fail_next = [httpx.ReadTimeout("lost")]
    with pytest.raises(AmbiguousError):
        await adapter.place_order(other)
    fake.plant(wire(other))
    fake.plant(wire(other))
    with pytest.raises(AmbiguousError, match="identical"):
        await adapter.order_status(other.client_order_id)


async def test_references_survive_a_restart_and_rejections_clear_the_entry(tmp_path: Path) -> None:
    adapter, fake, clock = await make(tmp_path)
    req = await request(adapter)
    await adapter.place_order(req)
    again = build(fake, tmp_path / "state.json", clock)
    await again.connect()
    assert [o.client_ref for o in await again.open_orders()] == [
        adapter.client_ref(req.client_order_id)
    ]
    fake.fail_next, fake.fail_only = (
        [httpx.Response(400, json={"message": "Invalid price"})],
        "POST",
    )
    bad = await request(adapter, limit_price=D("175"))
    with pytest.raises(OrderRejectedError):
        await adapter.place_order(bad)
    fake.fail_next = [httpx.ConnectError("down")]
    unsent = await request(adapter, limit_price=D("174"))
    with pytest.raises(TransientError):
        await adapter.place_order(unsent)
    state = parse_json((tmp_path / "state.json").read_text())
    assert set(state) == {adapter.client_ref(req.client_order_id)}


async def test_http_error_mapping(tmp_path: Path) -> None:
    adapter, fake, _ = await make(tmp_path)
    fake.fail_next, fake.fail_only = [httpx.Response(429, headers={"Retry-After": "3"})], "GET"
    with pytest.raises(RateLimitError):
        await adapter.positions()
    fake.fail_next, fake.fail_only = [httpx.Response(503)], "POST"
    with pytest.raises(AmbiguousError):
        await adapter.place_order(await request(adapter, limit_price=D("173")))


async def test_fills_come_from_execution_legs_with_stable_ids(tmp_path: Path) -> None:
    adapter, fake, _ = await make(tmp_path)
    req = await request(adapter, limit_price=D("191"))
    await adapter.place_order(req)
    status = await adapter.order_status(req.client_order_id)
    assert (
        status is not None
        and status.status is OrderStatus.FILLED
        and status.avg_fill_price == D("190.0")
    )
    fills = await adapter.executions_since(NOW - timedelta(days=1))
    assert [(f.quantity, f.price, f.fill_id) for f in fills] == [(D(10), D("190.0"), "3000001:0")]
    assert fills[0].client_order_id == adapter.client_ref(req.client_order_id)
    assert [f.fill_id for f in await adapter.executions_since(NOW - timedelta(days=1))] == [
        "3000001:0"
    ]
    assert [(p.instrument.key, p.quantity, p.avg_price) for p in await adapter.positions()] == [
        ("XNAS:AAPL", D(10), D("190.0"))
    ]
    working = await request(adapter, limit_price=D("180"), quantity=D(6))
    ack = await adapter.place_order(working)
    fake.fill(int(ack.broker_order_id or "0"), D(2), D("180"))
    part = await adapter.order_status(working.client_order_id)
    assert (
        part is not None
        and part.status is OrderStatus.PARTIALLY_FILLED
        and part.filled_quantity == 2
    )


async def test_replace_creates_a_new_order_id_and_the_reference_follows(tmp_path: Path) -> None:
    adapter, _, _ = await make(tmp_path)
    req = await request(adapter)
    ack = await adapter.place_order(req)
    new = await adapter.modify_order(
        ack.broker_order_id or "", OrderChanges(limit_price=D("181.50"))
    )
    assert new.broker_order_id != ack.broker_order_id
    status = await adapter.order_status(req.client_order_id)
    assert (
        status is not None
        and status.broker_order_id == new.broker_order_id
        and status.limit_price == D("181.50")
    )
    await adapter.cancel_order(new.broker_order_id or "")
    done = await adapter.order_status(req.client_order_id)
    assert done is not None and done.status is OrderStatus.CANCELLED
    with pytest.raises(OrderRejectedError):
        await adapter.cancel_order(new.broker_order_id or "")


def test_status_vocabulary() -> None:
    assert status_for("FILLED", D(10)) is OrderStatus.FILLED
    assert status_for("WORKING", D(0)) is OrderStatus.ACKNOWLEDGED
    assert status_for("QUEUED", D(3)) is OrderStatus.PARTIALLY_FILLED
    assert status_for("PENDING_ACKNOWLEDGEMENT", D(0)) is OrderStatus.SUBMITTING
    assert status_for("CANCELED", D(0)) is OrderStatus.CANCELLED
    assert status_for("REPLACED", D(0)) is OrderStatus.CANCELLED
    assert status_for("REJECTED", D(0)) is OrderStatus.REJECTED
    assert status_for("AWAITING_MANUAL_REVIEW", D(0)) is OrderStatus.UNKNOWN
    assert status_for("UNKNOWN", D(0)) is OrderStatus.UNKNOWN


async def test_account_quotes_history(tmp_path: Path) -> None:
    adapter, _, _ = await make(tmp_path)
    s = await adapter.account_summary()
    assert (
        s.equity.amount == D("100000.5")
        and s.cash.amount == D("40000.25")
        and s.margin_available.amount == D("90000.0")
    )
    inst = (await adapter.instrument_master())[0].instrument
    q = await anext(adapter.stream_quotes([inst]))
    assert q.bid == D("189.99") and q.ask == D("190.0") and q.bid_size == 100
    bars = await adapter.history(inst, Timeframe.D1, datetime(2026, 9, 1, tzinfo=UTC), NOW)
    assert len(bars) == 4 and all(b.low <= b.close <= b.high for b in bars)
    with pytest.raises(AdapterError):
        await adapter.history(inst, Timeframe.H4, datetime(2026, 9, 1, tzinfo=UTC), NOW)


async def test_calls_before_connect_are_not_sent(tmp_path: Path) -> None:
    fake = FakeSchwab()
    adapter = build(fake, tmp_path / "state.json")
    with pytest.raises(TransientError):
        await adapter.positions()
    assert fake.calls == []
    await adapter.aclose()
