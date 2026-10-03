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
    TransientError,
)
from bot.brokers.kotakneo import KotakNeoAdapter
from bot.brokers.kotakneo.adapter import SETTLE_WINDOW, status_for
from bot.brokers.ratelimit import RateLimiter, RateSpec
from bot.core.clock import FixedClock
from bot.core.dataio import parse_json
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
from tests.brokers.fakes.angelone import make_jwt
from tests.brokers.fakes.kotakneo import (
    BASE,
    CONSUMER,
    RELIANCE_TOK,
    SID,
    TRADE_TOKEN,
    FakeKotak,
    not_ok,
)

NOW = datetime(2026, 10, 1, 14, 0, tzinfo=UTC)  # 19:30 IST
FAST = RateLimiter({"default": RateSpec(D(10_000), 10_000), "orders": RateSpec(D(10_000), 10_000)})


def build(
    fake: FakeKotak,
    state: Path,
    clock: FixedClock | None = None,
    token: str = TRADE_TOKEN,
    issued: datetime | None = None,
) -> KotakNeoAdapter:
    return KotakNeoAdapter(
        Secret(CONSUMER),
        Secret(token),
        sid=SID,
        base_url=BASE,
        ucc="UCC1",
        state_file=state,
        token_issued_at=issued or NOW - timedelta(hours=1),
        transport=fake.transport,
        clock=clock or FixedClock(NOW),
        limiter=FAST,
        poll_seconds=0.001,
    )


async def make(tmp_path: Path) -> tuple[KotakNeoAdapter, FakeKotak, FixedClock]:
    fake, clock = FakeKotak(), FixedClock(NOW)
    adapter = build(fake, tmp_path / "state.json", clock)
    await adapter.connect()
    return adapter, fake, clock


async def request(adapter: KotakNeoAdapter, **over: Any) -> OrderRequest:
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


def wire_order(req: OrderRequest) -> dict[str, Any]:
    """The jData an order for ``req`` would carry, to plant it at the fake broker."""
    return {
        "am": "NO",
        "dq": "0",
        "es": "nse_cm",
        "mp": "0",
        "pc": "CNC",
        "pf": "N",
        "pr": format(req.limit_price, "f"),
        "pt": "L",
        "qt": str(int(req.quantity)),
        "rt": "DAY",
        "tp": "0",
        "ts": "RELIANCE-EQ",
        "tt": "B",
    }


async def test_scrip_master_from_documented_file_paths(tmp_path: Path) -> None:
    adapter, _, _ = await make(tmp_path)
    specs = {s.key: s for s in await adapter.instrument_master()}
    assert set(specs) == {
        "XNSE:RELIANCE",
        "XNSE:TCS",
        "XNSE:NIFTY26OCTFUT",
        "XNSE:NIFTY26OCT25000CE",
    }
    rel = specs["XNSE:RELIANCE"]
    assert rel.tokens["kotakneo"] == "nse_cm|2885|RELIANCE-EQ" and rel.lot_size == 1
    assert rel.tick_table is not None and rel.tick_table.tick_for(D(2500)) == D("0.05")
    fut = specs["XNSE:NIFTY26OCTFUT"]
    assert fut.instrument.asset_class is AssetClass.FUTURE and fut.lot_size == 75
    assert (
        fut.instrument.expiry is not None and fut.instrument.expiry.isoformat() == "2026-10-27"
    )  # epoch + 315511200
    assert specs["XNSE:NIFTY26OCT25000CE"].instrument.strike == D(25000)


async def test_master_failure_is_transient(tmp_path: Path) -> None:
    fake = FakeKotak()
    fake.master_status = 503
    adapter = build(fake, tmp_path / "s.json")
    with pytest.raises(TransientError):
        await adapter.connect()
    await adapter.aclose()


async def test_session_expiry_from_jwt_bad_session_and_headers(tmp_path: Path) -> None:
    adapter, fake, _ = await make(tmp_path)
    assert (await adapter.health()).ok
    assert adapter.session_expires_at == datetime(
        2026, 10, 1, 18, 30, tzinfo=UTC
    )  # next IST midnight (no JWT exp)
    jwt_adapter = build(FakeKotak(), tmp_path / "j.json", token=make_jwt(NOW + timedelta(hours=5)))
    assert jwt_adapter.session_expires_at == datetime.fromtimestamp(
        int((NOW + timedelta(hours=5)).timestamp()), UTC
    )
    with pytest.raises(AuthError, match="expired"):
        await build(FakeKotak(), tmp_path / "x.json", issued=NOW - timedelta(days=2)).connect()
    with pytest.raises(AuthError):
        await build(FakeKotak(), tmp_path / "y.json", token="wrong").connect()
    assert fake.bodies  # every body was a single form field jData


async def test_place_order_fields_and_write_ahead_state(tmp_path: Path) -> None:
    adapter, fake, _ = await make(tmp_path)
    req = await request(adapter, limit_price=D("2000.05"))
    ack = await adapter.place_order(req)
    sent = fake.orders[ack.broker_order_id or ""]["_bag"]
    assert (
        sent["ts"] == "RELIANCE-EQ"
        and sent["es"] == "nse_cm"
        and sent["pc"] == "CNC"
        and sent["pt"] == "L"
    )
    assert (
        sent["tt"] == "B"
        and sent["qt"] == "10"
        and sent["pr"] == "2000.05"
        and sent["rt"] == "DAY"
        and sent["am"] == "NO"
    )
    state = parse_json((tmp_path / "state.json").read_text())
    ref = adapter.client_ref(req.client_order_id)
    assert (
        state[ref]["order_no"] == ack.broker_order_id
        and state[ref]["instrument"] == "nse_cm|RELIANCE-EQ"
    )
    found = await adapter.order_status(req.client_order_id)
    assert (
        found is not None and found.client_ref == ref and found.status is OrderStatus.ACKNOWLEDGED
    )
    assert await adapter.order_status(new_client_order_id(Mode.PAPER)) is None  # never attempted


async def test_references_survive_a_restart_through_the_state_file(tmp_path: Path) -> None:
    adapter, fake, clock = await make(tmp_path)
    req = await request(adapter)
    await adapter.place_order(req)
    again = build(fake, tmp_path / "state.json", clock)
    await again.connect()
    ref = adapter.client_ref(req.client_order_id)
    assert (await again.order_status(req.client_order_id)) is not None
    assert [o.client_ref for o in await again.open_orders()] == [ref]
    with pytest.raises(OrderRejectedError) as dup:
        await again.place_order(req)
    assert dup.value.code == "DUPLICATE" and len(fake.orders) == 1


async def test_lost_ack_is_matched_to_exactly_one_order_by_parameters(tmp_path: Path) -> None:
    adapter, fake, _ = await make(tmp_path)
    req = await request(adapter, limit_price=D("1990"))
    fake.accept_then_drop = True
    with pytest.raises(AmbiguousError):
        await adapter.place_order(req)
    assert len(fake.orders) == 1
    found = await adapter.order_status(req.client_order_id)
    assert found is not None and found.client_ref == adapter.client_ref(req.client_order_id)
    again = await adapter.order_status(req.client_order_id)  # now bound to the order number
    assert again is not None and again.broker_order_id == found.broker_order_id
    with pytest.raises(OrderRejectedError):  # the guard sees it, so it cannot be sent twice
        await adapter.place_order(req)
    assert len(fake.orders) == 1


async def test_identical_candidates_and_unsettled_absence_stay_ambiguous(tmp_path: Path) -> None:
    adapter, fake, clock = await make(tmp_path)
    req = await request(adapter, limit_price=D("1990"))
    fake.fail_next, fake.fail_only = [httpx.ReadTimeout("lost")], "POST"
    with pytest.raises(AmbiguousError):
        await adapter.place_order(req)
    assert len(fake.orders) == 0
    with pytest.raises(
        AmbiguousError, match="settle"
    ):  # not in the book yet, but it may still arrive
        await adapter.order_status(req.client_order_id)
    clock.advance(SETTLE_WINDOW + timedelta(seconds=1))
    assert (
        await adapter.order_status(req.client_order_id) is None
    )  # confirmed absent after the window
    clock.set(NOW)  # the fake stamps orders with the fixed test time
    other = await request(adapter, limit_price=D("1985"))
    fake.fail_next = [httpx.ReadTimeout("lost")]
    with pytest.raises(AmbiguousError):
        await adapter.place_order(other)
    fake.inject_order(wire_order(other))
    fake.inject_order(wire_order(other))  # two identical orders: cannot tell which is ours
    with pytest.raises(AmbiguousError, match="identical"):
        await adapter.order_status(other.client_order_id)


async def test_definite_rejection_and_transient_failure_clear_the_write_ahead_entry(
    tmp_path: Path,
) -> None:
    adapter, fake, _ = await make(tmp_path)
    fake.fail_next, fake.fail_only = [not_ok("Invalid price", 1004)], "POST"
    rej = await request(adapter, limit_price=D("1980"))
    with pytest.raises(OrderRejectedError) as bad:
        await adapter.place_order(rej)
    assert bad.value.code == "1004"
    fake.fail_next = [httpx.ConnectError("down")]
    unsent = await request(adapter, limit_price=D("1970"))
    with pytest.raises(TransientError):
        await adapter.place_order(unsent)
    assert parse_json((tmp_path / "state.json").read_text()) == {}
    assert await adapter.order_status(unsent.client_order_id) is None and not fake.orders


async def test_products_stop_orders_and_unsupported_shapes(tmp_path: Path) -> None:
    adapter, fake, _ = await make(tmp_path)
    mis = await adapter.place_order(
        await request(adapter, product=ProductType.MIS, limit_price=D("1999"))
    )
    assert fake.orders[mis.broker_order_id or ""]["_bag"]["pc"] == "MIS"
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
    assert bag["pt"] == "SL-M" and bag["tp"] == "2400" and bag["tt"] == "S" and bag["pr"] == "0"
    before = len([c for c in fake.calls if c[1].endswith("/place")])
    for r in [
        await request(adapter, time_in_force=TimeInForce.GTC),
        await request(
            adapter, order_type=OrderType.TRAILING_STOP, limit_price=None, trail_amount=D(5)
        ),
    ]:
        with pytest.raises(OrderRejectedError):
            await adapter.place_order(r)
    assert len([c for c in fake.calls if c[1].endswith("/place")]) == before


async def test_marketable_order_fills_trades_and_positions(tmp_path: Path) -> None:
    adapter, fake, _ = await make(tmp_path)
    req = await request(adapter, limit_price=D("2501"))
    await adapter.place_order(req)
    status = await adapter.order_status(req.client_order_id)
    assert (
        status is not None
        and status.status is OrderStatus.FILLED
        and status.avg_fill_price == D("2500.00")
    )
    fills = await adapter.executions_since(NOW - timedelta(days=1))
    assert len(fills) == 1 and fills[0].client_order_id == adapter.client_ref(req.client_order_id)
    assert fills[0].quantity == 10 and fills[0].price == D("2500.00")
    assert [f.fill_id for f in await adapter.executions_since(NOW - timedelta(days=1))] == [
        fills[0].fill_id
    ]  # stable ids
    positions = await adapter.positions()
    assert [(p.instrument.key, p.quantity, p.avg_price) for p in positions] == [
        ("XNSE:RELIANCE", D(10), D("2500.00"))
    ]
    assert fake.positions[RELIANCE_TOK]["qty"] == 10


async def test_modify_and_cancel(tmp_path: Path) -> None:
    adapter, _, _ = await make(tmp_path)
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


def test_status_vocabulary() -> None:
    assert status_for("complete", D(10)) is OrderStatus.FILLED
    assert status_for("open", D(0)) is OrderStatus.ACKNOWLEDGED
    assert status_for("open", D(3)) is OrderStatus.PARTIALLY_FILLED
    assert status_for("open pending", D(0)) is OrderStatus.SUBMITTING
    assert status_for("after market order req received", D(0)) is OrderStatus.ACKNOWLEDGED
    assert status_for("cancelled", D(0)) is OrderStatus.CANCELLED
    assert status_for("rejected", D(0)) is OrderStatus.REJECTED
    assert status_for("something new", D(0)) is OrderStatus.UNKNOWN


async def test_account_quotes_history(tmp_path: Path) -> None:
    adapter, _, _ = await make(tmp_path)
    s = await adapter.account_summary()
    assert (
        s.equity.amount == D("100000.75")
        and s.margin_used.amount == D("10000.25")
        and s.cash.amount == D("90000.50")
    )
    inst = next(i for i in await adapter.instrument_master() if i.key == "XNSE:RELIANCE").instrument
    q = await anext(adapter.stream_quotes([inst]))
    assert q.bid == D("2499.90") and q.ask == D("2500.00") and q.bid_size == 100
    bars = await adapter.history(inst, Timeframe.D1, datetime(2026, 9, 1, tzinfo=UTC), NOW)
    assert len(bars) == 4 and all(b.low <= b.close <= b.high for b in bars)
    with pytest.raises(AdapterError):
        await adapter.history(inst, Timeframe.H4, datetime(2026, 9, 1, tzinfo=UTC), NOW)


async def test_calls_before_connect_are_not_sent(tmp_path: Path) -> None:
    fake = FakeKotak()
    adapter = build(fake, tmp_path / "state.json")
    with pytest.raises(TransientError):
        await adapter.positions()
    assert fake.calls == []
    await adapter.aclose()
