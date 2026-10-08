"""Alpaca adapter against the stateful fake (REST + trade_updates websocket)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal as D

import httpx
import pytest

from bot.brokers.alpaca import AlpacaAdapter, mapping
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
from bot.core.clock import FixedClock
from bot.core.enums import AssetClass, Mode, OrderStatus, OrderType, Side, Timeframe, TimeInForce
from bot.core.ids import new_client_order_id
from bot.core.instruments import Instrument
from bot.core.orders import OrderRequest
from bot.core.secrets import Secret
from tests.brokers.fakes.alpaca import KEY_ID, SECRET, STAMP, FakeAlpaca, FakeSocket, jerr

NOW = datetime(2026, 10, 1, 15, 0, tzinfo=UTC)
AAPL = Instrument(symbol="AAPL", exchange="XNAS", asset_class=AssetClass.EQUITY, currency="USD")
BTC = Instrument(symbol="BTC/USD", exchange="CRYPTO", asset_class=AssetClass.CRYPTO, currency="USD")
FAST = RateSpec(D(10_000), 10_000)


def make(**kw: object) -> tuple[AlpacaAdapter, FakeAlpaca]:
    fake = FakeAlpaca()
    params: dict[str, object] = dict(
        paper=True, transport=fake.transport, clock=FixedClock(NOW), limiter=RateLimiter({"default": FAST}),
    )  # fmt: skip
    params.update(kw)
    return AlpacaAdapter(KEY_ID, Secret(SECRET), **params), fake  # type: ignore[arg-type]


@pytest.fixture
async def alpaca() -> AsyncIterator[tuple[AlpacaAdapter, FakeAlpaca]]:
    adapter, fake = make()
    await adapter.connect()
    yield adapter, fake
    await adapter.aclose()


def req(**kw: object) -> OrderRequest:
    base: dict[str, object] = dict(
        client_order_id=new_client_order_id(Mode.PAPER), mode=Mode.PAPER, instrument=AAPL, side=Side.BUY,
        order_type=OrderType.LIMIT, quantity=D("10"), limit_price=D("100.00"), strategy_id="s",
        strategy_version="1", created_at=NOW,
    )  # fmt: skip
    base.update(kw)
    return OrderRequest(**base)  # type: ignore[arg-type]


class TestConnectionAndAuth:
    async def test_paper_is_the_default_and_live_is_explicit(self) -> None:
        assert make()[0].paper is True
        assert make(paper=False)[0].paper is False
        assert mapping.BROKER == "alpaca"

    async def test_bad_credentials_and_blocked_account(self) -> None:
        fake = FakeAlpaca()
        bad = AlpacaAdapter(
            KEY_ID,
            Secret("wrong"),
            transport=fake.transport,
            limiter=RateLimiter({"default": FAST}),
        )
        with pytest.raises(AuthError):
            await bad.connect()
        adapter, fake2 = make()
        fake2.account["trading_blocked"] = True
        with pytest.raises(AuthError, match="blocked"):
            await adapter.connect()

    async def test_health_reports_environment_and_blocking(
        self, alpaca: tuple[AlpacaAdapter, FakeAlpaca]
    ) -> None:
        adapter, fake = alpaca
        health = await adapter.health()
        assert health.ok and "paper" in health.detail
        fake.account["status"] = "ACCOUNT_UPDATED"
        assert not (await adapter.health()).ok
        fake.fail_next.append(httpx.ConnectError("down"))
        assert not (await adapter.health()).ok

    async def test_secret_never_appears_in_repr(
        self, alpaca: tuple[AlpacaAdapter, FakeAlpaca]
    ) -> None:
        assert SECRET not in repr(alpaca[0]) and SECRET not in str(alpaca[0].__dict__)


class TestOrders:
    async def test_order_body(self, alpaca: tuple[AlpacaAdapter, FakeAlpaca]) -> None:
        adapter, fake = alpaca
        r = req(quantity=D("0.50"), limit_price=D("100.00"))
        ack = await adapter.place_order(r)
        order = fake.orders[ack.broker_order_id]
        assert (
            order["client_order_id"] == r.client_order_id and len(r.client_order_id) == 28
        )  # full id, no tag games
        assert (
            order["symbol"],
            order["qty"],
            order["side"],
            order["type"],
            order["time_in_force"],
        ) == ("AAPL", "0.5", "buy", "limit", "day")
        assert order["limit_price"] == "100.00" and ack.status is OrderStatus.ACKNOWLEDGED

    async def test_types_and_tif(self, alpaca: tuple[AlpacaAdapter, FakeAlpaca]) -> None:
        adapter, fake = alpaca
        await adapter.place_order(
            req(
                order_type=OrderType.TRAILING_STOP,
                limit_price=None,
                trail_amount=D("2.50"),
                side=Side.SELL,
                reduce_only=True,
            )
        )
        await adapter.place_order(
            req(
                order_type=OrderType.STOP,
                limit_price=None,
                stop_price=D("90.00"),
                side=Side.SELL,
                reduce_only=True,
                time_in_force=TimeInForce.GTC,
            )
        )
        rows = list(fake.orders.values())
        assert (
            rows[0]["type"] == "trailing_stop"
            and rows[1]["stop_price"] == "90.00"
            and rows[1]["time_in_force"] == "gtc"
        )
        with pytest.raises(NotSupportedError):
            await adapter.place_order(
                req(time_in_force=TimeInForce.GTD, expire_at=NOW.replace(day=2))
            )
        with pytest.raises(NotSupportedError, match="crypto"):
            await adapter.place_order(
                req(instrument=BTC, limit_price=D("60000"), quantity=D("0.001"))
            )

    async def test_duplicate_client_order_id_is_refused_either_way(
        self, alpaca: tuple[AlpacaAdapter, FakeAlpaca]
    ) -> None:
        adapter, fake = alpaca
        r = req()
        await adapter.place_order(r)
        with pytest.raises(OrderRejectedError):
            await adapter.place_order(r)
        unguarded, fake2 = make(guard_duplicates=False)
        await unguarded.connect()
        await unguarded.place_order(r)
        with pytest.raises(
            OrderRejectedError
        ) as caught:  # the broker's own 422 is the second line of defence
            await unguarded.place_order(r)
        assert caught.value.code == "40010001"
        assert len(fake.orders) == len(fake2.orders) == 1

    async def test_replace_gives_a_new_id_and_the_original_id_still_resolves(
        self, alpaca: tuple[AlpacaAdapter, FakeAlpaca]
    ) -> None:
        adapter, fake = alpaca
        r = req(limit_price=D("100.00"))
        ack = await adapter.place_order(r)
        new = await adapter.modify_order(
            ack.broker_order_id, OrderChanges(limit_price=D("101.00"), quantity=D(5))
        )
        assert (
            new.broker_order_id != ack.broker_order_id
            and fake.orders[ack.broker_order_id]["status"] == "replaced"
        )
        status = await adapter.order_status(r.client_order_id)  # follows replaced_by
        assert status is not None and status.broker_order_id == new.broker_order_id
        assert (
            status.limit_price == D("101.00")
            and status.quantity == D(5)
            and status.client_ref == r.client_order_id
        )
        open_orders = (
            await adapter.open_orders()
        )  # the child has its own random client id; we map it back
        assert [(o.broker_order_id, o.client_ref) for o in open_orders] == [
            (new.broker_order_id, r.client_order_id)
        ]
        with pytest.raises(OrderRejectedError, match="nothing to modify"):
            await adapter.modify_order(new.broker_order_id, OrderChanges())
        with pytest.raises(NotSupportedError):
            await adapter.modify_order(
                new.broker_order_id, OrderChanges(order_type=OrderType.MARKET)
            )
        with pytest.raises(OrderRejectedError):
            await adapter.modify_order(
                ack.broker_order_id, OrderChanges(limit_price=D("99.00"))
            )  # already replaced

    async def test_cancel_errors(self, alpaca: tuple[AlpacaAdapter, FakeAlpaca]) -> None:
        adapter, _ = alpaca
        ack = await adapter.place_order(
            req(order_type=OrderType.MARKET, limit_price=None)
        )  # fills at once
        with pytest.raises(OrderRejectedError, match="not cancelable"):
            await adapter.cancel_order(ack.broker_order_id)
        with pytest.raises(OrderRejectedError):
            await adapter.cancel_order("missing")

    @pytest.mark.parametrize(
        ("row", "expected"),
        [
            ({"status": "new"}, OrderStatus.ACKNOWLEDGED),
            ({"status": "new", "filled_qty": "3"}, OrderStatus.PARTIALLY_FILLED),
            ({"status": "partially_filled", "filled_qty": "3"}, OrderStatus.PARTIALLY_FILLED),
            ({"status": "filled"}, OrderStatus.FILLED),
            ({"status": "canceled"}, OrderStatus.CANCELLED),
            ({"status": "done_for_day"}, OrderStatus.CANCELLED),
            ({"status": "replaced"}, OrderStatus.CANCELLED),
            ({"status": "expired"}, OrderStatus.EXPIRED),
            ({"status": "rejected"}, OrderStatus.REJECTED),
            ({"status": "pending_new"}, OrderStatus.SUBMITTING),
            ({"status": "accepted"}, OrderStatus.SUBMITTING),
            ({"status": "accepted_for_bidding"}, OrderStatus.SUBMITTING),
            ({"status": "held"}, OrderStatus.SUBMITTING),
            ({"status": "calculated"}, OrderStatus.SUBMITTING),
            ({"status": "pending_cancel"}, OrderStatus.ACKNOWLEDGED),
            ({"status": "pending_replace", "filled_qty": "1"}, OrderStatus.PARTIALLY_FILLED),
            ({"status": "stopped"}, OrderStatus.ACKNOWLEDGED),
            ({"status": "suspended"}, OrderStatus.UNKNOWN),
            ({"status": "brand_new"}, OrderStatus.UNKNOWN),
        ],
    )
    def test_status_mapping(self, row: dict[str, str], expected: OrderStatus) -> None:
        assert mapping.status_for(row) is expected

    async def test_order_status_unknown_is_none(
        self, alpaca: tuple[AlpacaAdapter, FakeAlpaca]
    ) -> None:
        assert await alpaca[0].order_status(new_client_order_id(Mode.PAPER)) is None


class TestFailureMapping:
    async def test_submit_failures(self, alpaca: tuple[AlpacaAdapter, FakeAlpaca]) -> None:
        adapter, fake = alpaca
        fake.fail_only = "POST"
        cases: list[tuple[httpx.Response | Exception, type[AdapterError]]] = [
            (httpx.ConnectError("x"), TransientError),
            (httpx.ReadTimeout("x"), AmbiguousError),
            (httpx.Response(503, text="x"), AmbiguousError),
            (httpx.Response(504, text="x"), AmbiguousError),
            (httpx.Response(429, text="slow"), RateLimitError),
            (jerr(403, 40110000, "forbidden"), AuthError),
            (jerr(422, 40310000, "insufficient buying power"), OrderRejectedError),
        ]
        for scripted, expected in cases:
            fake.fail_next.append(scripted)
            with pytest.raises(expected):
                await adapter.place_order(req())
        assert fake.orders == {}

    async def test_422_carries_the_brokers_code(
        self, alpaca: tuple[AlpacaAdapter, FakeAlpaca]
    ) -> None:
        adapter, fake = alpaca
        fake.fail_only = "POST"
        fake.fail_next.append(jerr(422, 40310000, "insufficient buying power"))
        with pytest.raises(OrderRejectedError) as caught:
            await adapter.place_order(req())
        assert caught.value.code == "40310000" and "buying power" in str(caught.value)


class TestAccountAndData:
    async def test_account_summary(self, alpaca: tuple[AlpacaAdapter, FakeAlpaca]) -> None:
        acct = await alpaca[0].account_summary()
        assert acct.equity.amount == D("100000.50") and acct.cash.amount == D("60000.25")
        assert acct.margin_used.amount == D(10000) and acct.margin_available.amount == D("90000.50")
        assert acct.buying_power is not None and acct.buying_power.amount == D("200001.00")

    async def test_instrument_master_filters_and_maps_exchanges(
        self, alpaca: tuple[AlpacaAdapter, FakeAlpaca]
    ) -> None:
        by_key = {s.key: s for s in await alpaca[0].instrument_master()}
        assert set(by_key) == {
            "XNAS:AAPL",
            "XNYS:IBM",
            "ARCX:SPY",
            "CRYPTO:BTC/USD",
        }  # OTC and inactive dropped
        aapl, ibm, btc = by_key["XNAS:AAPL"], by_key["XNYS:IBM"], by_key["CRYPTO:BTC/USD"]
        assert (
            aapl.allows_fractional and aapl.allows_short and aapl.quantity_step == D("0.000000001")
        )
        assert not ibm.allows_fractional and not ibm.allows_short and ibm.quantity_step == D(1)
        assert (
            btc.instrument.asset_class is AssetClass.CRYPTO
            and btc.tick_table is not None
            and btc.min_quantity == D("0.0001")
        )

    async def test_positions_long_short_and_crypto_symbol_normalisation(
        self, alpaca: tuple[AlpacaAdapter, FakeAlpaca]
    ) -> None:
        adapter, fake = alpaca
        fake.positions = {
            "AAPL": {
                "symbol": "AAPL",
                "qty": "5",
                "side": "long",
                "avg_entry_price": "180.5",
                "current_price": "189.35",
                "unrealized_pl": "44.25",
                "asset_class": "us_equity",
                "exchange": "NASDAQ",
            },
            "IBM": {
                "symbol": "IBM",
                "qty": "3",
                "side": "short",
                "avg_entry_price": "151",
                "current_price": "150",
                "asset_class": "us_equity",
                "exchange": "NYSE",
            },
            "BTCUSD": {
                "symbol": "BTCUSD",
                "qty": "0.25",
                "side": "long",
                "avg_entry_price": "60000",
                "current_price": "61000",
                "asset_class": "crypto",
                "exchange": "CRYPTO",
            },
        }
        got = {p.instrument.key: p for p in await adapter.positions()}
        assert got["XNAS:AAPL"].quantity == D(5) and got["XNAS:AAPL"].unrealized_pnl is not None
        assert got["XNAS:AAPL"].unrealized_pnl.amount == D("44.25")  # type: ignore[union-attr]
        assert got["XNYS:IBM"].quantity == D(-3) and got["CRYPTO:BTC/USD"].quantity == D("0.25")
        fake.positions["ZZZ"] = {
            "symbol": "ZZZ",
            "qty": "1",
            "side": "long",
            "avg_entry_price": "1",
            "current_price": "1",
            "exchange": "NYSE",
        }
        with pytest.raises(AdapterError, match="instrument master"):
            await adapter.positions()

    async def test_fill_activities(self, alpaca: tuple[AlpacaAdapter, FakeAlpaca]) -> None:
        adapter, _ = alpaca
        await adapter.place_order(req(order_type=OrderType.MARKET, limit_price=None))
        fills = await adapter.executions_since(datetime(2026, 10, 1, tzinfo=UTC))
        assert (
            len(fills) == 1
            and fills[0].price == D("189.35")
            and fills[0].instrument_key == "XNAS:AAPL"
        )
        assert fills[0].exchange_ts == datetime(
            2026, 10, 1, 15, 0, 0, 123456, tzinfo=UTC
        )  # 9 digits trimmed to 6

    async def test_history_paginates(self, alpaca: tuple[AlpacaAdapter, FakeAlpaca]) -> None:
        adapter, _ = alpaca
        bars = await adapter.history(AAPL, Timeframe.D1, datetime(2026, 9, 1, tzinfo=UTC), NOW)
        assert (
            [b.exchange_ts.day for b in bars] == [29, 30]
            and bars[0].close == D("189.9")
            and bars[0].volume == D(1234567)
        )
        fake = alpaca[1]
        crypto = await adapter.history(BTC, Timeframe.D1, datetime(2026, 9, 1, tzinfo=UTC), NOW)
        assert [b.exchange_ts.day for b in crypto] == [29, 30] and crypto[0].volume == D("12.5")
        assert (
            "feed" not in fake.crypto_queries[-1]
            and fake.crypto_queries[-1]["symbols"] == "BTC/USD"
        )

    async def test_option_chain_joins_contracts_and_snapshots(
        self, alpaca: tuple[AlpacaAdapter, FakeAlpaca]
    ) -> None:
        adapter, fake = alpaca
        chain = await adapter.option_chain(
            "AAPL",
            expiry_from=datetime(2026, 11, 1, tzinfo=UTC).date(),
            expiry_to=datetime(2026, 12, 1, tzinfo=UTC).date(),
        )
        by_strike = {q.spec.instrument.strike: q for q in chain.quotes}
        assert sorted(by_strike) == [
            D(190),
            D(200),
        ]  # 210 is not tradable, 220 has no quote: both left out
        short = by_strike[D(190)]
        assert (short.bid, short.ask, short.implied_vol) == (D("5.0"), D("5.05"), D("0.26"))
        assert short.spec.multiplier == D(100) and short.spec.instrument.exchange == "XCBO"
        assert short.as_of == datetime(
            2026, 10, 1, 14, 59, 57, tzinfo=UTC
        )  # the vendor's time, not ours
        assert chain.expiries() == [datetime(2026, 11, 20, tzinfo=UTC).date()]
        assert fake.option_queries[-1]["feed"] == "indicative"

    async def test_quote_polling_for_stocks_and_crypto(
        self, alpaca: tuple[AlpacaAdapter, FakeAlpaca]
    ) -> None:
        adapter, _ = alpaca
        stream = adapter.stream_quotes([AAPL])
        q = await asyncio.wait_for(anext(stream), 1)
        assert (q.bid, q.ask, q.last) == (
            D("189.34"),
            D("189.36"),
            D("189.35"),
        ) and q.bid_size == D(2)
        await stream.aclose()
        mixed = adapter.stream_quotes([AAPL, BTC])  # G-16: crypto quotes from v1beta3 snapshots
        quotes = [await asyncio.wait_for(anext(mixed), 1) for _ in range(2)]
        await mixed.aclose()
        btc = next(x for x in quotes if x.instrument_key == BTC.key)
        assert btc.bid is not None and btc.ask is not None and btc.bid < btc.ask

    def test_time_parsing(self) -> None:
        assert mapping.parse_time("2021-03-16T18:38:01.937734Z") == datetime(
            2021, 3, 16, 18, 38, 1, 937734, tzinfo=UTC
        )
        assert mapping.parse_time("2021-03-16T18:38:01Z") == datetime(
            2021, 3, 16, 18, 38, 1, tzinfo=UTC
        )
        assert mapping.parse_time("2021-03-16T18:38:01.5-04:00") == datetime(
            2021, 3, 16, 22, 38, 1, 500000, tzinfo=UTC
        )
        assert mapping.parse_time(STAMP).microsecond == 123456

    async def test_clock_helpers(self, alpaca: tuple[AlpacaAdapter, FakeAlpaca]) -> None:
        adapter, _ = alpaca
        assert await adapter.is_market_open() is True
        assert (await adapter.market_hours_note()).total_seconds() == 22.5 * 3600


class TestStream:
    def fill_message(self, event: str = "fill", exec_id: str = "e1") -> dict[str, object]:
        return {
            "stream": "trade_updates",
            "data": {
                "event": event,
                "execution_id": exec_id,
                "price": "189.35",
                "qty": "4",
                "timestamp": STAMP,
                "order": {"id": "o1", "client_order_id": "P-xyz", "symbol": "AAPL", "side": "buy"},
            },
        }

    async def test_fills_arrive_over_the_socket_including_binary_frames(self) -> None:
        sock = FakeSocket()

        async def connect(url: str) -> FakeSocket:
            assert url == "wss://paper-api.alpaca.markets/stream"
            return sock

        adapter, _ = make(ws_connect=connect)
        await adapter.connect()
        stream = adapter.stream_fills()
        sock.push({"stream": "authorization", "data": {"status": "authorized"}})
        sock.push({"stream": "listening", "data": {"streams": ["trade_updates"]}}, binary=False)
        sock.push({"stream": "trade_updates", "data": {"event": "new", "order": {}}})
        sock.push(self.fill_message("partial_fill", "e1"))
        sock.push(self.fill_message("fill", "e2"), binary=False)
        first, second = (
            await asyncio.wait_for(anext(stream), 1),
            await asyncio.wait_for(anext(stream), 1),
        )
        assert (
            (first.fill_id, second.fill_id) == ("e1", "e2")
            and first.quantity == D(4)
            and first.price == D("189.35")
        )
        assert first.client_order_id == "P-xyz" and first.instrument_key == "XNAS:AAPL"
        assert sock.sent[0]["action"] == "auth" and sock.sent[0]["key"] == KEY_ID
        assert sock.sent[1] == {"action": "listen", "data": {"streams": ["trade_updates"]}}
        await stream.aclose()
        assert sock.closed

    async def test_drop_surfaces_as_transient_and_unauthorised_as_auth(self) -> None:
        sock = FakeSocket()

        async def connect(url: str) -> FakeSocket:
            return sock

        adapter, _ = make(ws_connect=connect)
        await adapter.connect()
        stream = adapter.stream_fills()
        sock.push(ConnectionError("reset"))
        with pytest.raises(TransientError, match="dropped"):
            await asyncio.wait_for(anext(stream), 1)
        assert sock.closed
        sock2 = FakeSocket()

        async def connect2(url: str) -> FakeSocket:
            return sock2

        adapter2, _ = make(ws_connect=connect2)
        await adapter2.connect()
        stream2 = adapter2.stream_fills()
        sock2.push({"stream": "authorization", "data": {"status": "unauthorized"}})
        with pytest.raises(AuthError):
            await asyncio.wait_for(anext(stream2), 1)

    async def test_live_uses_the_live_stream_url(self) -> None:
        urls: list[str] = []
        sock = FakeSocket()

        async def connect(url: str) -> FakeSocket:
            urls.append(url)
            return sock

        adapter, _ = make(paper=False, ws_connect=connect)
        await adapter.connect()
        stream = adapter.stream_fills()
        sock.push(ConnectionError("x"))
        with pytest.raises(TransientError):
            await anext(stream)
        assert urls == ["wss://api.alpaca.markets/stream"]
