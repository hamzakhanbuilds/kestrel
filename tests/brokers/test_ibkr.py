"""IBKR adapter against a fake IB that returns real ib_async data classes."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal as D

import pytest
from ib_async import IB, BarData, Contract, Forex, Future, Option, Position, Stock

from bot.brokers.base import (
    AdapterError,
    AmbiguousError,
    NotSupportedError,
    OrderChanges,
    OrderRejectedError,
    TransientError,
)
from bot.brokers.ibkr import IbkrAdapter, RestartWindow, mapping
from bot.brokers.ibkr.pacing import HistoricalPacer
from bot.core.clock import FixedClock
from bot.core.enums import (
    AssetClass,
    Mode,
    OptionType,
    OrderStatus,
    OrderType,
    Side,
    Timeframe,
    TimeInForce,
)
from bot.core.ids import new_client_order_id
from bot.core.instruments import Instrument
from bot.core.orders import OrderRequest
from tests.brokers.fakes.ib import NOW, FakeIB

AAPL = Instrument(symbol="AAPL", exchange="XNAS", asset_class=AssetClass.EQUITY, currency="USD")


def make(**kw: object) -> tuple[IbkrAdapter, FakeIB, FixedClock]:
    ib, clock = FakeIB(), FixedClock(NOW)
    params: dict[str, object] = dict(
        ib=ib, clock=clock, universe=[AAPL], ack_timeout=timedelta(milliseconds=50)
    )
    params.update(kw)
    return IbkrAdapter(**params), ib, clock  # type: ignore[arg-type]


@pytest.fixture
async def ibkr() -> tuple[IbkrAdapter, FakeIB, FixedClock]:
    adapter, ib, clock = make()
    await adapter.connect()
    await adapter.instrument_master()
    return adapter, ib, clock


def req(**kw: object) -> OrderRequest:
    base: dict[str, object] = dict(
        client_order_id=new_client_order_id(Mode.PAPER), mode=Mode.PAPER, instrument=AAPL, side=Side.BUY,
        order_type=OrderType.LIMIT, quantity=D(10), limit_price=D("100.00"), strategy_id="s", strategy_version="1",
        created_at=NOW,
    )  # fmt: skip
    base.update(kw)
    return OrderRequest(**base)  # type: ignore[arg-type]


def test_every_ib_method_the_adapter_uses_exists_in_the_installed_ib_async() -> None:
    """Guards against typos and API drift: the fake cannot catch a method that does not exist."""
    used = [
        "connectAsync",
        "disconnect",
        "isConnected",
        "reqMarketDataType",
        "managedAccounts",
        "accountSummaryAsync",
        "positions",
        "portfolio",
        "qualifyContractsAsync",
        "reqContractDetailsAsync",
        "reqMarketRuleAsync",
        "trades",
        "openTrades",
        "reqAllOpenOrdersAsync",
        "reqCompletedOrdersAsync",
        "placeOrder",
        "cancelOrder",
        "reqExecutionsAsync",
        "reqMktData",
        "cancelMktData",
        "reqHistoricalDataAsync",
        "whatIfOrderAsync",
    ]
    ib = IB()
    assert [n for n in used if not hasattr(ib, n)] == []
    assert [
        e
        for e in ("errorEvent", "disconnectedEvent", "execDetailsEvent", "pendingTickersEvent")
        if not hasattr(ib, e)
    ] == []


class TestSafetyConfiguration:
    def test_socket_must_be_local(self) -> None:
        for host in ("127.0.0.1", "localhost", "::1"):
            make(host=host)
        with pytest.raises(AdapterError, match="loopback"):
            make(host="192.168.1.20")
        make(host="192.168.1.20", allow_remote=True)

    async def test_default_ports(self) -> None:
        for app, paper, port in (
            ("gateway", True, 4002),
            ("gateway", False, 4001),
            ("tws", True, 7497),
            ("tws", False, 7496),
        ):
            adapter, ib, _ = make(app=app, paper=paper)
            await adapter.connect()
            assert ib.connect_args[:2] == ("127.0.0.1", port)

    async def test_connect_failure_is_transient(self) -> None:
        adapter, ib, _ = make()
        ib.connect_error = ConnectionRefusedError("refused")
        with pytest.raises(TransientError, match="cannot reach"):
            await adapter.connect()

    async def test_restart_window_blocks_orders_and_reconnects(self) -> None:
        window = RestartWindow(time(14, 55), timedelta(minutes=10))  # 14:55-15:05 UTC, NOW = 15:00
        adapter, ib, clock = make(restart_window_utc=window)
        with pytest.raises(TransientError, match="restart window"):
            await adapter.connect()
        clock.set(NOW + timedelta(minutes=6))
        await adapter.connect()
        await adapter.instrument_master()
        clock.set(NOW + timedelta(minutes=1))
        health = await adapter.health()
        assert not health.ok and health.restart_window and "restart window" in health.detail
        with pytest.raises(TransientError, match="restart window"):
            await adapter.place_order(req())
        assert RestartWindow(time(23, 55), timedelta(minutes=10)).contains(
            datetime(2026, 10, 2, 0, 3, tzinfo=UTC)
        )  # spans midnight
        assert not RestartWindow(time(23, 55), timedelta(minutes=10)).contains(
            datetime(2026, 10, 2, 0, 6, tzinfo=UTC)
        )

    async def test_disconnect_event_marks_the_adapter_down(
        self, ibkr: tuple[IbkrAdapter, FakeIB, FixedClock]
    ) -> None:
        adapter, ib, _ = ibkr
        ib.disconnect()
        assert not (await adapter.health()).ok
        with pytest.raises(TransientError):
            await adapter.account_summary()


class TestOrders:
    async def test_order_fields_and_ids(self, ibkr: tuple[IbkrAdapter, FakeIB, FixedClock]) -> None:
        adapter, ib, _ = ibkr
        r = req()
        ack = await adapter.place_order(r)
        trade = ib.trades()[0]
        assert (
            trade.order.orderRef,
            trade.order.action,
            trade.order.orderType,
            trade.order.tif,
        ) == (r.client_order_id, "BUY", "LMT", "DAY")
        assert (
            trade.order.totalQuantity == 10.0
            and trade.order.lmtPrice == 100.0
            and trade.contract.conId == 4242
        )
        assert (
            ack.broker_order_id == str(trade.order.permId)
            and ack.status is OrderStatus.ACKNOWLEDGED
        )

    async def test_rejection_surfaces_the_ib_reason(
        self, ibkr: tuple[IbkrAdapter, FakeIB, FixedClock]
    ) -> None:
        adapter, ib, _ = ibkr
        ib.reject_next = "Order rejected - reason: insufficient margin"
        with pytest.raises(OrderRejectedError, match="insufficient margin"):
            await adapter.place_order(req())

    async def test_no_acknowledgement_is_ambiguous_not_failed(
        self, ibkr: tuple[IbkrAdapter, FakeIB, FixedClock]
    ) -> None:
        adapter, ib, clock = ibkr
        ib.silent = True
        r = req()

        async def tick() -> None:  # advance the injected clock so the ack deadline passes
            for _ in range(20):
                clock.advance(timedelta(milliseconds=20))
                await asyncio.sleep(0)

        ticker = asyncio.create_task(tick())
        with pytest.raises(AmbiguousError):
            await adapter.place_order(r)
        await ticker
        status = await adapter.order_status(
            r.client_order_id
        )  # the order IS at IB: the lookup finds it
        assert status is not None and status.status is OrderStatus.SUBMITTING

    async def test_unsupported_features_fail_before_sending(
        self, ibkr: tuple[IbkrAdapter, FakeIB, FixedClock]
    ) -> None:
        adapter, ib, _ = ibkr
        with pytest.raises(NotSupportedError):
            await adapter.place_order(
                req(time_in_force=TimeInForce.GTD, expire_at=NOW + timedelta(days=1))
            )
        assert ib.trades() == []
        nyse_unknown = AAPL.model_copy(update={"exchange": "XTAI", "symbol": "TSM"})
        with pytest.raises(NotSupportedError):
            await adapter.place_order(req(instrument=nyse_unknown))

    async def test_duplicate_is_refused(self, ibkr: tuple[IbkrAdapter, FakeIB, FixedClock]) -> None:
        adapter, ib, _ = ibkr
        r = req()
        await adapter.place_order(r)
        with pytest.raises(OrderRejectedError, match="already exists"):
            await adapter.place_order(r)
        assert len(ib.trades()) == 1

    async def test_modify_keeps_the_order_id_and_cancel_works_with_either_id(
        self, ibkr: tuple[IbkrAdapter, FakeIB, FixedClock]
    ) -> None:
        adapter, ib, _ = ibkr
        ack = await adapter.place_order(req(limit_price=D("100.00")))
        again = await adapter.modify_order(
            ack.broker_order_id,
            OrderChanges(limit_price=D("101.5"), quantity=D(5), stop_price=D("99")),
        )
        assert again.broker_order_id == ack.broker_order_id
        trade = ib.trades()[0]
        assert (trade.order.lmtPrice, trade.order.totalQuantity, trade.order.auxPrice) == (
            101.5,
            5.0,
            99.0,
        )
        with pytest.raises(NotSupportedError):
            await adapter.modify_order(
                ack.broker_order_id, OrderChanges(order_type=OrderType.MARKET)
            )
        await adapter.cancel_order(str(trade.order.orderId))  # the session order id also resolves
        assert (await adapter.order_status(trade.order.orderRef)).status is OrderStatus.CANCELLED  # type: ignore[union-attr]
        with pytest.raises(OrderRejectedError):
            await adapter.modify_order(ack.broker_order_id, OrderChanges(limit_price=D("1")))
        with pytest.raises(OrderRejectedError):
            await adapter.cancel_order("nope")

    async def test_order_status_pulls_orders_from_other_sessions(
        self, ibkr: tuple[IbkrAdapter, FakeIB, FixedClock]
    ) -> None:
        adapter, ib, _ = ibkr
        r = req()
        await adapter.place_order(r)
        ib.calls.clear()
        status = await adapter.order_status(r.client_order_id)
        assert (
            status is not None
            and status.client_ref == r.client_order_id
            and status.quantity == D(10)
        )
        assert status.limit_price == D("100.0") and status.instrument_key == "XNAS:AAPL"
        assert ib.calls == ["reqAllOpenOrders", "reqCompletedOrders"]  # restart recovery path
        assert await adapter.order_status(new_client_order_id(Mode.PAPER)) is None

    @pytest.mark.parametrize(
        ("ib_status", "filled", "remaining", "expected"),
        [
            ("PendingSubmit", 0, 10, OrderStatus.SUBMITTING),
            ("ApiPending", 0, 10, OrderStatus.SUBMITTING),
            ("PreSubmitted", 0, 10, OrderStatus.ACKNOWLEDGED),
            ("Submitted", 0, 10, OrderStatus.ACKNOWLEDGED),
            ("Submitted", 4, 6, OrderStatus.PARTIALLY_FILLED),
            ("PendingCancel", 0, 10, OrderStatus.ACKNOWLEDGED),
            ("Cancelled", 0, 10, OrderStatus.CANCELLED),
            ("ApiCancelled", 0, 10, OrderStatus.CANCELLED),
            ("Filled", 10, 0, OrderStatus.FILLED),
            ("Inactive", 0, 10, OrderStatus.REJECTED),
            ("Weird", 0, 10, OrderStatus.UNKNOWN),
        ],
    )
    def test_status_mapping(
        self, ib_status: str, filled: int, remaining: int, expected: OrderStatus
    ) -> None:
        assert mapping.status_for(ib_status, D(filled), D(remaining)) is expected


class TestAccountAndPositions:
    async def test_account_summary_uses_base_currency_and_settled_cash(
        self, ibkr: tuple[IbkrAdapter, FakeIB, FixedClock]
    ) -> None:
        acct = await ibkr[0].account_summary()
        assert (
            acct.equity.amount == D("100000.50") and acct.equity.currency == "USD"
        )  # the EUR line is ignored
        assert acct.unsettled_cash is not None and acct.unsettled_cash.amount == D(
            5000
        )  # total cash - settled cash
        assert acct.margin_used.amount == D(10000) and acct.margin_available.amount == D("85000.5")
        assert acct.buying_power is not None and acct.account_id == "DU1"

    async def test_positions_convert_avg_cost_and_marks(
        self, ibkr: tuple[IbkrAdapter, FakeIB, FixedClock]
    ) -> None:
        from ib_async import PortfolioItem

        adapter, ib, _ = ibkr
        stock = Stock("AAPL", "SMART", "USD", primaryExchange="NASDAQ", conId=4242)
        fut = Future(
            "ES", "20261218", "CME", multiplier="50", currency="USD", conId=5, localSymbol="ESZ6"
        )
        ib.positions_list = [
            Position("DU1", stock, 10.0, 180.5),
            Position("DU1", fut, -2.0, 250000.0),
            Position("DU1", stock, 0.0, 1.0),
        ]
        ib.portfolio_list = [PortfolioItem(stock, 10.0, 189.35, 1893.5, 180.5, 88.5, 0.0, "DU1")]
        got = {p.instrument.key: p for p in await adapter.positions()}
        assert (
            got["XNAS:AAPL"].quantity == D(10)
            and got["XNAS:AAPL"].avg_price == D("180.5")
            and got["XNAS:AAPL"].mark_price == D("189.35")
        )
        es = got["XCME:ESZ6"]
        assert es.quantity == D(-2) and es.avg_price == D(
            5000
        )  # avgCost 250,000 includes the 50x multiplier
        ib.positions_list = [
            Position("DU1", Stock("XYZ", "SMART", "USD", primaryExchange="PINK"), 1.0, 1.0)
        ]
        with pytest.raises(NotSupportedError):
            await adapter.positions()

    async def test_instrument_master_from_contract_details_and_market_rules(
        self, ibkr: tuple[IbkrAdapter, FakeIB, FixedClock]
    ) -> None:
        adapter, _, _ = ibkr
        (spec,) = await adapter.instrument_master()
        assert (
            spec.key == "XNAS:AAPL"
            and spec.lot_size == D(1)
            and spec.tokens == {"ibkr": "4242"}
            and not spec.allows_fractional
        )
        assert spec.tick_table is not None
        assert spec.tick_table.tick_for(D("0.5")) == D("0.0001") and spec.tick_table.tick_for(
            D("150")
        ) == D("0.01")

    async def test_what_if_margin(self, ibkr: tuple[IbkrAdapter, FakeIB, FixedClock]) -> None:
        margin = await ibkr[0].what_if_margin(req())
        assert margin is not None and margin.amount == D("1234.5") and margin.currency == "USD"


class TestFillsAndData:
    async def test_fills_stream_and_recovery(
        self, ibkr: tuple[IbkrAdapter, FakeIB, FixedClock]
    ) -> None:
        adapter, ib, _ = ibkr
        stream = adapter.stream_fills()
        pending = asyncio.ensure_future(anext(stream))
        await asyncio.sleep(0)
        r = req(order_type=OrderType.MARKET, limit_price=None)
        await adapter.place_order(r)  # the fake fills it at 189.35 and emits execDetailsEvent
        fill = await asyncio.wait_for(pending, 1)
        assert fill.price == D("189.35") and fill.quantity == D(10) and fill.side is Side.BUY
        assert fill.client_order_id == r.client_order_id and fill.instrument_key == "XNAS:AAPL"
        assert fill.fees is not None and fill.fees.amount == D(1) and fill.exchange_ts == NOW
        recovered = await adapter.executions_since(NOW - timedelta(hours=1))
        assert [f.fill_id for f in recovered] == [fill.fill_id] and "20260930" not in ib.calls[-1]
        assert "UTC" in ib.calls[-1]
        await stream.aclose()
        assert ib.execDetailsEvent.handlers == []  # the handler is unsubscribed

    async def test_stream_raises_transient_when_the_connection_drops(
        self, ibkr: tuple[IbkrAdapter, FakeIB, FixedClock]
    ) -> None:
        adapter, ib, _ = ibkr
        stream = adapter.stream_fills()
        pending = asyncio.ensure_future(anext(stream))
        await asyncio.sleep(0)
        ib.disconnect()
        with pytest.raises(TransientError, match="dropped"):
            await asyncio.wait_for(pending, 1)

    async def test_quotes(self, ibkr: tuple[IbkrAdapter, FakeIB, FixedClock]) -> None:
        adapter, ib, _ = ibkr
        stream = adapter.stream_quotes([AAPL])
        pending = asyncio.ensure_future(anext(stream))
        await asyncio.sleep(0.01)
        ib.pendingTickersEvent.emit(ib.marketdata)
        q = await asyncio.wait_for(pending, 1)
        assert (q.bid, q.ask, q.last, q.bid_size) == (
            D("189.34"),
            D("189.36"),
            D("189.35"),
            D(2),
        ) and q.exchange_ts == NOW
        await stream.aclose()
        assert "cancelMktData" in ib.calls

    async def test_history_chunks_and_paces(
        self, ibkr: tuple[IbkrAdapter, FakeIB, FixedClock]
    ) -> None:
        adapter, ib, _ = ibkr
        ib.history_rows = [BarData(date=datetime(2026, 9, 30, 13, 30, tzinfo=UTC), open=189.1, high=190.2, low=188.3, close=189.9, volume=1234.0),
                           BarData(date=date(2026, 10, 1), open=189.9, high=191.0, low=189.5, close=190.5, volume=999.0)]  # fmt: skip
        bars = await adapter.history(
            AAPL, Timeframe.D1, datetime(2026, 9, 1, tzinfo=UTC), datetime(2026, 10, 2, tzinfo=UTC)
        )
        assert [b.close for b in bars] == [D("189.9"), D("190.5")] and bars[0].open == D("189.1")
        assert [c for c in ib.calls if c.startswith("history")] == ["history:32 D:1 day"]
        ib.calls.clear()
        await adapter.history(
            AAPL, Timeframe.M5, datetime(2026, 9, 1, tzinfo=UTC), datetime(2026, 9, 20, tzinfo=UTC)
        )
        assert [c for c in ib.calls if c.startswith("history")] == [
            "history:7 D:5 mins",
            "history:7 D:5 mins",
            "history:6 D:5 mins",
        ]
        with pytest.raises(NotSupportedError):
            await adapter.history(AAPL, Timeframe.S1, NOW, NOW)


class TestPacer:
    """Bug class #16: queue instead of violating IBKR's historical-data pacing rules."""

    def make(self) -> tuple[HistoricalPacer, list[float], list[float]]:
        now, sleeps = [0.0], []

        async def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            now[0] += seconds

        return HistoricalPacer(monotonic=lambda: now[0], sleep=sleep), sleeps, now

    async def test_identical_requests_wait_15_seconds(self) -> None:
        pacer, sleeps, _ = self.make()
        await pacer.acquire("same", "c1")
        assert await pacer.acquire("same", "c1") == 15 and sleeps == [15]
        assert await pacer.acquire("different", "c2") == 0

    async def test_60_requests_per_10_minutes(self) -> None:
        pacer, sleeps, now = self.make()
        for i in range(60):
            await pacer.acquire(f"r{i}", f"c{i}")
            now[0] += 1
        waited = await pacer.acquire(
            "r60", "c60"
        )  # the 61st must wait for the first to leave the window
        assert waited == 600 - 60 and now[0] == 600  # t=60 now; first request at t=0 expires at 600

    async def test_bid_ask_counts_double(self) -> None:
        pacer, sleeps, now = self.make()
        for i in range(30):
            await pacer.acquire(f"r{i}", f"c{i}", cost=2)
            now[0] += 1
        assert await pacer.acquire("next", "cx") > 0  # 60 units used after only 30 requests

    async def test_six_requests_for_one_contract_in_two_seconds_are_spread(self) -> None:
        pacer, sleeps, now = self.make()
        for i in range(5):
            assert await pacer.acquire(f"r{i}", "same-contract") == 0
        assert (
            await pacer.acquire("r5", "same-contract") == 2
        )  # the 6th waits out the 2-second window


class TestMapping:
    def test_float_to_decimal_is_exact_and_unset_markers_are_none(self) -> None:
        assert (
            mapping.dec(189.35) == D("189.35")
            and mapping.dec(0.1) == D("0.1")
            and mapping.dec(3) == D(3)
        )
        assert mapping.dec("12.50") == D("12.50")
        for unset in (float("nan"), float("inf"), -1.0, 1.7976931348623157e308, None, D("NaN")):
            assert mapping.dec(unset) is None

    def test_contracts_roundtrip(self) -> None:
        assert (
            isinstance(mapping.contract_for(AAPL), Stock)
            and mapping.contract_for(AAPL).primaryExchange == "NASDAQ"
        )
        fut = Instrument(
            symbol="ESZ6",
            exchange="XCME",
            asset_class=AssetClass.FUTURE,
            currency="USD",
            underlying="ES",
            expiry=date(2026, 12, 18),
        )
        c = mapping.contract_for(fut, D(50))
        assert isinstance(c, Future) and (
            c.symbol,
            c.lastTradeDateOrContractMonth,
            c.exchange,
            c.multiplier,
        ) == ("ES", "20261218", "CME", "50")
        opt = Instrument(symbol="AAPL261120C00190000", exchange="XNAS", asset_class=AssetClass.OPTION, currency="USD", underlying="AAPL",
                         expiry=date(2026, 11, 20), strike=D(190), option_type=OptionType.CALL)  # fmt: skip
        oc = mapping.contract_for(opt, D(100))
        assert isinstance(oc, Option) and (oc.right, oc.strike) == ("C", 190.0)
        fx = Instrument(
            symbol="EUR/USD", exchange="FOREX", asset_class=AssetClass.FX, currency="USD"
        )
        assert isinstance(mapping.contract_for(fx), Forex)
        back = mapping.instrument_for(Stock("AAPL", "SMART", "USD", primaryExchange="NASDAQ"))
        assert back == AAPL
        opt_back = mapping.instrument_for(
            Option(
                "AAPL",
                "20261120",
                190.0,
                "C",
                "SMART",
                "100",
                "USD",
                localSymbol="AAPL  261120C00190000",
                primaryExchange="NASDAQ",
            )
        )
        assert (
            opt_back.strike == D(190)
            and opt_back.option_type is OptionType.CALL
            and opt_back.symbol == "AAPL261120C00190000"
        )
        with pytest.raises(NotSupportedError):
            mapping.instrument_for(Contract(secType="BOND"))

    def test_tick_table_falls_back_to_flat_when_rules_are_misaligned(self) -> None:
        from ib_async import PriceIncrement

        bad = [PriceIncrement(0.0, 0.01), PriceIncrement(1.005, 0.01)]
        table = mapping.tick_table_from_rule(bad, D("0.01"))
        assert table is not None and table.tick_for(D(500)) == D("0.01")
        assert mapping.tick_table_from_rule(None, None) is None

    def test_time_helpers(self) -> None:
        assert mapping.utc(datetime(2026, 10, 1, 9, 30)) == datetime(2026, 10, 1, 9, 30, tzinfo=UTC)  # noqa: DTZ001
        assert mapping.utc(date(2026, 10, 1)) == datetime(2026, 10, 1, tzinfo=UTC)
        assert mapping.side_for("BOT") is Side.BUY and mapping.side_for("SLD") is Side.SELL
        with pytest.raises(ValueError):
            mapping.utc("2026-10-01")
