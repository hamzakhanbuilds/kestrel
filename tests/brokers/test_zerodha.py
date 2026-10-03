"""Zerodha Kite adapter against the stateful fake of the documented API."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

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
from bot.brokers.ratelimit import RateLimiter, RateSpec
from bot.brokers.zerodha import KiteAdapter, mapping
from bot.brokers.zerodha.session import (
    checksum,
    login_url,
    parse_kite_time,
    token_expiry,
)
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
from bot.core.instruments import Instrument
from bot.core.orders import OrderRequest
from bot.core.secrets import Secret
from tests.brokers.fakes.kite import (
    ACCESS_TOKEN,
    API_KEY,
    API_SECRET,
    INSTRUMENTS_CSV,
    FakeKite,
    err,
)

NOW = datetime(2026, 10, 1, 4, 30, tzinfo=UTC)  # 10:00 IST
RELIANCE = Instrument(
    symbol="RELIANCE", exchange="XNSE", asset_class=AssetClass.EQUITY, currency="INR"
)
FAST = {"default": RateSpec(D(10_000), 10_000)}


def make(**kw: object) -> tuple[KiteAdapter, FakeKite, FixedClock]:
    fake, clock = FakeKite(), FixedClock(NOW)
    params: dict[str, object] = dict(
        access_token=Secret(ACCESS_TOKEN), token_issued_at=NOW, transport=fake.transport, clock=clock,
        limiter=RateLimiter(FAST), poll_interval=timedelta(milliseconds=1),
    )  # fmt: skip
    params.update(kw)
    return KiteAdapter(API_KEY, **params), fake, clock  # type: ignore[arg-type]


@pytest.fixture
async def kite() -> AsyncIterator[tuple[KiteAdapter, FakeKite, FixedClock]]:
    adapter, fake, clock = make()
    await adapter.connect()
    yield adapter, fake, clock
    await adapter.aclose()


def req(**kw: object) -> OrderRequest:
    base: dict[str, object] = dict(
        client_order_id=new_client_order_id(Mode.LIVE), mode=Mode.LIVE, instrument=RELIANCE, side=Side.BUY,
        order_type=OrderType.LIMIT, quantity=D(10), limit_price=D("2500.05"), product=ProductType.CNC,
        strategy_id="s", strategy_version="1", created_at=NOW,
    )  # fmt: skip
    base.update(kw)
    return OrderRequest(**base)  # type: ignore[arg-type]


class TestSession:
    def test_login_url_and_checksum(self) -> None:
        assert login_url("abc") == "https://kite.zerodha.com/connect/login?v=3&api_key=abc"
        assert len(checksum("k", "r", "s")) == 64 and checksum("k", "r", "s") != checksum(
            "k", "r", "S"
        )

    def test_token_expires_at_6am_ist_next_day(self) -> None:
        # 10:00 IST Thursday -> 06:00 IST Friday = 00:30Z Friday
        assert token_expiry(NOW) == datetime(2026, 10, 2, 0, 30, tzinfo=UTC)
        before_6 = datetime(2026, 10, 1, 0, 0, tzinfo=UTC)  # 05:30 IST: expires in 30 minutes
        assert token_expiry(before_6) == datetime(2026, 10, 1, 0, 30, tzinfo=UTC)
        assert token_expiry(datetime(2026, 10, 1, 0, 30, tzinfo=UTC)) == datetime(
            2026, 10, 2, 0, 30, tzinfo=UTC
        )

    def test_kite_timestamps_are_ist(self) -> None:
        assert parse_kite_time("2026-10-01 09:15:00") == datetime(2026, 10, 1, 3, 45, tzinfo=UTC)
        assert parse_kite_time("2026-10-01T09:15:00+0530") == datetime(
            2026, 10, 1, 3, 45, tzinfo=UTC
        )

    async def test_customer_login_flow_exchanges_request_token(self) -> None:
        fake, clock = FakeKite(), FixedClock(NOW)
        adapter = KiteAdapter(
            API_KEY, transport=fake.transport, clock=clock, limiter=RateLimiter(FAST)
        )
        with pytest.raises(AuthError, match="must log in"):
            await adapter.connect()
        with pytest.raises(AuthError):
            await adapter.complete_login("reqtoken", Secret("wrong-secret"))
        expiry = await adapter.complete_login("reqtoken", Secret(API_SECRET))
        assert expiry == datetime(2026, 10, 2, 0, 30, tzinfo=UTC) == adapter.session_expires_at
        await adapter.connect()
        assert "access_token" not in repr(adapter)  # the token never shows in repr
        await adapter.aclose()

    async def test_expired_session_blocks_orders_and_health_reports_it(
        self, kite: tuple[KiteAdapter, FakeKite, FixedClock]
    ) -> None:
        adapter, fake, clock = kite
        clock.set(datetime(2026, 10, 2, 0, 29, tzinfo=UTC))
        health = await adapter.health()
        assert (
            health.ok and "expires" in health.detail and health.session_expires_at is not None
        )  # early warning
        clock.set(datetime(2026, 10, 2, 0, 30, tzinfo=UTC))
        with pytest.raises(AuthError, match="expired"):
            await adapter.place_order(req())
        assert not (await adapter.health()).ok
        assert [c for c in fake.calls if c[0] == "POST"] == []  # nothing was sent

    async def test_broker_rejects_token(
        self, kite: tuple[KiteAdapter, FakeKite, FixedClock]
    ) -> None:
        adapter, fake, _ = kite
        fake.token_valid = False
        with pytest.raises(AuthError):
            await adapter.account_summary()


class TestOrders:
    async def test_limit_order_fields(self, kite: tuple[KiteAdapter, FakeKite, FixedClock]) -> None:
        adapter, fake, _ = kite
        r = req()
        ack = await adapter.place_order(r)
        order = fake.orders[0]
        assert ack.broker_order_id == order["order_id"] and ack.client_order_id == r.client_order_id
        assert order["tag"] == mapping.client_ref(r.client_order_id) and len(order["tag"]) == 20
        assert (order["exchange"], order["tradingsymbol"], order["product"], order["validity"]) == (
            "NSE",
            "RELIANCE",
            "CNC",
            "DAY",
        )
        assert order["price"] == 2500.05 and order["quantity"] == 10

    async def test_market_orders_carry_market_protection(
        self, kite: tuple[KiteAdapter, FakeKite, FixedClock]
    ) -> None:
        adapter, fake, _ = kite
        await adapter.place_order(req(order_type=OrderType.MARKET, limit_price=None))
        assert (
            fake.orders[0]["status"] == "COMPLETE"
        )  # the fake rejects market orders without market_protection
        protected, fake2, _ = make(market_protection="5")
        await protected.connect()
        await protected.place_order(
            req(
                order_type=OrderType.STOP,
                limit_price=None,
                stop_price=D("2400.00"),
                side=Side.SELL,
                reduce_only=True,
            )
        )
        assert (
            fake2.orders[0]["trigger_price"] == 2400.0 and fake2.orders[0]["order_type"] == "SL-M"
        )

    def test_client_ref_is_20_alphanumeric_characters_and_unique(self) -> None:
        refs = {mapping.client_ref(new_client_order_id(Mode.LIVE)) for _ in range(2000)}
        assert len(refs) == 2000 and all(len(r) == 20 and r.isalnum() for r in refs)
        cid = new_client_order_id(Mode.LIVE)
        assert (
            mapping.client_ref(cid)[0] == "L"
            and mapping.client_ref(cid.replace("L-", "P-", 1))[0] == "P"
        )
        with pytest.raises(NotSupportedError):
            mapping.client_ref("L-short")

    @pytest.mark.parametrize(
        "changes",
        [
            {"order_type": OrderType.TRAILING_STOP, "limit_price": None, "trail_amount": D(5)},
            {"time_in_force": TimeInForce.GTC},
            {"time_in_force": TimeInForce.FOK},
            {"product": ProductType.CASH},
            {"product": ProductType.MARGIN},
        ],
    )
    async def test_unsupported_features_fail_before_any_request(
        self, kite: tuple[KiteAdapter, FakeKite, FixedClock], changes: dict[str, object]
    ) -> None:
        adapter, fake, _ = kite
        before = len(fake.calls)
        with pytest.raises(NotSupportedError):
            await adapter.place_order(req(**changes))
        assert len(fake.calls) == before

    async def test_fractional_and_wrong_exchange(
        self, kite: tuple[KiteAdapter, FakeKite, FixedClock]
    ) -> None:
        adapter, fake, _ = kite
        with pytest.raises(OrderRejectedError):
            await adapter.place_order(req(quantity=D("1.5")))
        nyse = Instrument(
            symbol="IBM", exchange="XNYS", asset_class=AssetClass.EQUITY, currency="USD"
        )
        with pytest.raises(NotSupportedError):
            await adapter.place_order(req(instrument=nyse))
        assert not [c for c in fake.calls if c[0] == "POST"]

    async def test_exchange_segments(self) -> None:
        under = frozenset({"USDINR"})
        fut = Instrument(
            symbol="NIFTY26OCTFUT",
            exchange="XNSE",
            asset_class=AssetClass.FUTURE,
            currency="INR",
            underlying="NIFTY",
            expiry=NOW.date(),
        )
        assert mapping.exchange_for(fut, under) == "NFO"
        assert mapping.exchange_for(fut.model_copy(update={"exchange": "XBOM"}), under) == "BFO"
        assert mapping.exchange_for(fut.model_copy(update={"underlying": "USDINR"}), under) == "CDS"
        assert (
            mapping.exchange_for(
                fut.model_copy(update={"exchange": "XMCX", "underlying": "CRUDEOIL"}), under
            )
            == "MCX"
        )
        assert (
            mapping.exchange_for(RELIANCE.model_copy(update={"exchange": "XBOM"}), under) == "BSE"
        )

    async def test_modify_and_cancel_paths(
        self, kite: tuple[KiteAdapter, FakeKite, FixedClock]
    ) -> None:
        adapter, fake, _ = kite
        ack = await adapter.place_order(req(limit_price=D("1750.00")))
        await adapter.modify_order(
            ack.broker_order_id,
            OrderChanges(quantity=D(20), limit_price=D("1751.00"), stop_price=D("1700.00")),
        )
        assert (fake.orders[0]["quantity"], fake.orders[0]["price"]) == (20, 1751.0)
        with pytest.raises(OrderRejectedError, match="nothing to modify"):
            await adapter.modify_order(ack.broker_order_id, OrderChanges())
        await adapter.cancel_order(ack.broker_order_id)
        with pytest.raises(OrderRejectedError):
            await adapter.modify_order(ack.broker_order_id, OrderChanges(limit_price=D("1700.00")))
        with pytest.raises(OrderRejectedError):
            await adapter.cancel_order("nope")

    async def test_kite_does_not_dedupe_so_the_adapter_must(self) -> None:
        r = req(limit_price=D("1750.00"))
        guarded, fake, _ = make()
        await guarded.connect()
        await guarded.place_order(r)
        with pytest.raises(OrderRejectedError, match="already exists"):
            await guarded.place_order(r)
        assert len(fake.orders) == 1
        unguarded, fake2, _ = make(guard_duplicates=False)
        await unguarded.connect()
        await unguarded.place_order(r)
        await unguarded.place_order(r)
        assert len(fake2.orders) == 2  # documents the broker behaviour the guard protects against

    @pytest.mark.parametrize(
        ("kite_status", "filled", "expected"),
        [
            ("COMPLETE", 10, OrderStatus.FILLED),
            ("CANCELLED", 0, OrderStatus.CANCELLED),
            ("CANCELLED", 4, OrderStatus.CANCELLED),
            ("REJECTED", 0, OrderStatus.REJECTED),
            ("OPEN", 0, OrderStatus.ACKNOWLEDGED),
            ("OPEN", 4, OrderStatus.PARTIALLY_FILLED),
            ("TRIGGER PENDING", 0, OrderStatus.ACKNOWLEDGED),
            ("CANCEL PENDING", 0, OrderStatus.ACKNOWLEDGED),
            ("MODIFY PENDING", 4, OrderStatus.PARTIALLY_FILLED),
            ("PUT ORDER REQ RECEIVED", 0, OrderStatus.SUBMITTING),
            ("VALIDATION PENDING", 0, OrderStatus.SUBMITTING),
            ("OPEN PENDING", 0, OrderStatus.SUBMITTING),
            ("SOMETHING NEW", 0, OrderStatus.UNKNOWN),
        ],
    )
    def test_status_mapping(self, kite_status: str, filled: int, expected: OrderStatus) -> None:
        assert mapping.status_for(kite_status, D(filled), D(10)) is expected

    async def test_order_status_picks_latest_and_reports_rejection(
        self, kite: tuple[KiteAdapter, FakeKite, FixedClock]
    ) -> None:
        adapter, fake, _ = kite
        r = req(limit_price=D("1750.00"))
        await adapter.place_order(r)
        fake.orders[0].update(status="REJECTED", status_message="RMS:Margin Exceeds")
        status = await adapter.order_status(r.client_order_id)
        assert (
            status is not None
            and status.status is OrderStatus.REJECTED
            and status.reject_reason == "RMS:Margin Exceeds"
        )
        assert status.limit_price == D("1750.0") and status.instrument_key == "XNSE:RELIANCE"
        assert await adapter.order_status(new_client_order_id(Mode.LIVE)) is None


class TestFailureMapping:
    """The OMS relies on these types: Transient = not sent, Ambiguous = may have been sent."""

    async def test_place_order_failure_modes(
        self, kite: tuple[KiteAdapter, FakeKite, FixedClock]
    ) -> None:
        adapter, fake, _ = kite
        fake.fail_only = "POST"  # the duplicate guard's read must succeed; the submit must fail
        cases: list[tuple[httpx.Response | Exception, type[AdapterError]]] = [
            (httpx.ConnectError("refused"), TransientError),
            (httpx.ConnectTimeout("slow"), TransientError),
            (httpx.ReadTimeout("no reply"), AmbiguousError),
            (httpx.RemoteProtocolError("reset"), AmbiguousError),
            (httpx.Response(502, text="Bad gateway"), AmbiguousError),
            (httpx.Response(504, text="timeout"), AmbiguousError),
            (httpx.Response(503, text="down"), AmbiguousError),
            (httpx.Response(429, headers={"Retry-After": "2"}, text="slow down"), RateLimitError),
            (err(403, "TokenException", "expired"), AuthError),
            (err(400, "InputException", "bad"), OrderRejectedError),
            (err(400, "MarginException", "Insufficient funds"), OrderRejectedError),
            (err(400, "HoldingException", "no holdings"), OrderRejectedError),
            (err(400, "OrderException", "rejected"), OrderRejectedError),
        ]
        for scripted, expected in cases:
            fake.fail_next.append(scripted)
            with pytest.raises(expected):
                await adapter.place_order(req(client_order_id=new_client_order_id(Mode.LIVE)))
            # after a failed *submit* the duplicate guard's status query must not have been consumed wrongly
        assert fake.orders == []

    async def test_reads_never_report_ambiguous(
        self, kite: tuple[KiteAdapter, FakeKite, FixedClock]
    ) -> None:
        adapter, fake, _ = kite
        for scripted in (httpx.ReadTimeout("slow"), httpx.Response(502, text="x")):
            fake.fail_next.append(scripted)
            with pytest.raises(TransientError):
                await adapter.open_orders()

    async def test_rate_limit_response_penalises_the_bucket(self) -> None:
        slept: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            slept.append(seconds)

        ticks = iter(range(0, 10**12, 1_000))
        limiter = RateLimiter(
            {"default": RateSpec(D(1), 1)}, monotonic_ns=lambda: next(ticks), sleep=fake_sleep
        )
        adapter, fake, _ = make(limiter=limiter)
        await adapter.connect()
        fake.fail_next.append(httpx.Response(429, headers={"Retry-After": "3"}, text=""))
        with pytest.raises(RateLimitError) as caught:
            await adapter.account_summary()
        assert caught.value.retry_after == timedelta(seconds=3)
        await adapter.health()
        assert slept and max(slept) >= 3  # the next call waited out the penalty


class TestDataCalls:
    async def test_account_summary(self, kite: tuple[KiteAdapter, FakeKite, FixedClock]) -> None:
        adapter, fake, _ = kite
        fake.holdings = [
            {
                "tradingsymbol": "RELIANCE",
                "exchange": "NSE",
                "quantity": 10,
                "t1_quantity": 0,
                "average_price": 2400.0,
                "last_price": 2500.0,
            }
        ]
        acct = await adapter.account_summary()
        # net 150,000.5 + debits 25,000 + holdings 25,000 + unrealised -500
        assert acct.equity.amount == D("199500.5") and acct.equity.currency == "INR"
        assert acct.cash.amount == D("150000.5") and acct.margin_used.amount == D(25000)

    async def test_positions_and_holdings(
        self, kite: tuple[KiteAdapter, FakeKite, FixedClock]
    ) -> None:
        adapter, fake, _ = kite
        await adapter.place_order(req(order_type=OrderType.MARKET, limit_price=None))
        fake.holdings = [
            {
                "tradingsymbol": "RELIANCE",
                "exchange": "NSE",
                "quantity": 5,
                "t1_quantity": 2,
                "average_price": 2400.0,
                "last_price": 2500.0,
            }
        ]
        positions = await adapter.positions()
        assert [(p.instrument.key, p.quantity, p.product) for p in positions] == [
            ("XNSE:RELIANCE", D(10), ProductType.CNC),
            ("XNSE:RELIANCE", D(7), ProductType.CNC),
        ]
        assert positions[0].avg_price == D("2500.0") and positions[0].mark_price == D("2500.0")

    async def test_unknown_instrument_in_a_position_is_an_error_not_a_guess(
        self, kite: tuple[KiteAdapter, FakeKite, FixedClock]
    ) -> None:
        adapter, fake, _ = kite
        fake.positions[("NSE", "MYSTERY", "CNC")] = {
            "tradingsymbol": "MYSTERY",
            "exchange": "NSE",
            "product": "CNC",
            "quantity": 3,
            "average_price": 10.0,
            "last_price": 10.0,
        }
        with pytest.raises(AdapterError, match="instrument master"):
            await adapter.positions()

    async def test_instrument_master(self, kite: tuple[KiteAdapter, FakeKite, FixedClock]) -> None:
        adapter, _, _ = kite
        by_key = {s.key: s for s in await adapter.instrument_master()}
        assert set(by_key) == {
            "XNSE:RELIANCE",
            "XNSE:NIFTY26OCTFUT",
            "XNSE:NIFTY26OCT24500CE",
            "XNSE:NIFTY26OCT24500PE",
            "XMCX:CRUDEOIL26OCTFUT",
        }
        fut = by_key["XNSE:NIFTY26OCTFUT"]
        assert (
            fut.lot_size == D(75) and fut.instrument.expiry and fut.instrument.underlying == "NIFTY"
        )
        assert (
            fut.tick_table is not None
            and fut.tick_table.tick_for(D(25000)) == D("0.1")
            and fut.tokens == {"zerodha": "12345678"}
        )
        ce = by_key["XNSE:NIFTY26OCT24500CE"].instrument
        assert (ce.asset_class, ce.strike, ce.option_type.value) == (
            AssetClass.OPTION,
            D(24500),
            "CALL",
        )  # type: ignore[union-attr]
        assert by_key["XMCX:CRUDEOIL26OCTFUT"].lot_size == D(100)
        assert by_key["XNSE:RELIANCE"].as_of == NOW.date()
        assert (
            "WEIRD" not in INSTRUMENTS_CSV.split("XX")[0] or "XNSE:WEIRD" not in by_key
        )  # unknown types are skipped

    def test_bad_csv_rows_are_skipped_not_guessed(self) -> None:
        csv = (
            "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,instrument_type,segment,exchange\n"
            "1,1,A,A,0,,0,0.05,0,EQ,NSE,NSE\n2,2,B,B,0,,0,abc,1,EQ,NSE,NSE\n3,3,C,C,0,,0,0.05,1,EQ,NSE,ZZZ\n4,4,,D,0,,0,0.05,1,EQ,NSE,NSE\n"
        )
        assert mapping.parse_instruments(csv, NOW.date()) == []

    async def test_history(self, kite: tuple[KiteAdapter, FakeKite, FixedClock]) -> None:
        adapter, _, _ = kite
        bars = await adapter.history(
            RELIANCE,
            Timeframe.D1,
            datetime(2026, 9, 29, tzinfo=UTC),
            datetime(2026, 10, 2, tzinfo=UTC),
        )
        assert [b.exchange_ts for b in bars] == [
            datetime(2026, 9, 30, 3, 45, tzinfo=UTC),
            datetime(2026, 10, 1, 3, 45, tzinfo=UTC),
        ]
        assert bars[1].close == D(2515) and bars[1].volume == D(23456)
        only_one = await adapter.history(
            RELIANCE,
            Timeframe.D1,
            datetime(2026, 10, 1, tzinfo=UTC),
            datetime(2026, 10, 2, tzinfo=UTC),
        )
        assert len(only_one) == 1
        with pytest.raises(NotSupportedError):
            await adapter.history(RELIANCE, Timeframe.S1, NOW, NOW)
        with pytest.raises(NotSupportedError):
            await adapter.history(
                RELIANCE.model_copy(update={"symbol": "NOPE"}), Timeframe.D1, NOW, NOW
            )

    async def test_fill_recovery_and_streaming_dedupe(
        self, kite: tuple[KiteAdapter, FakeKite, FixedClock]
    ) -> None:
        adapter, _, _ = kite
        await adapter.place_order(req(order_type=OrderType.MARKET, limit_price=None))
        await adapter.place_order(req(order_type=OrderType.MARKET, limit_price=None))
        recovered = await adapter.executions_since(datetime(2026, 10, 1, tzinfo=UTC))
        assert (
            len(recovered) == 2
            and recovered[0].price == D("2500.0")
            and recovered[0].broker_order_id
        )
        assert await adapter.executions_since(datetime(2026, 10, 2, tzinfo=UTC)) == []
        stream = adapter.stream_fills()
        first, second = (
            await asyncio.wait_for(anext(stream), 1),
            await asyncio.wait_for(anext(stream), 1),
        )
        assert {first.fill_id, second.fill_id} == {f.fill_id for f in recovered}
        with pytest.raises(TimeoutError):  # no duplicates are re-delivered on later polls
            await asyncio.wait_for(anext(stream), 0.05)
        await stream.aclose()

    async def test_quote_polling(self, kite: tuple[KiteAdapter, FakeKite, FixedClock]) -> None:
        adapter, _, _ = kite
        stream = adapter.stream_quotes([RELIANCE])
        q = await asyncio.wait_for(anext(stream), 1)
        assert (
            q.instrument_key == "XNSE:RELIANCE"
            and q.bid == D("2499.95")
            and q.ask == D("2500.05")
            and q.last == D("2500.0")
        )
        assert q.exchange_ts == datetime(2026, 10, 1, 4, 30, tzinfo=UTC)
        await stream.aclose()

    async def test_rate_limits_are_below_the_documented_ceilings(self) -> None:
        from bot.brokers.zerodha.adapter import _RATES

        assert (
            _RATES["orders"].per_second * 60 < 400 and _RATES["orders"].capacity <= 10
        )  # 400/min, 10/s
        assert (
            _RATES["quote"].per_second < 1
            and _RATES["historical"].per_second < 3
            and _RATES["default"].per_second < 10
        )

    def test_static_ip_note(self) -> None:
        assert "IP Whitelist" in KiteAdapter.static_ip_note()
