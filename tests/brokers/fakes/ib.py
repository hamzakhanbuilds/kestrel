"""A fake ``ib_async.IB`` that returns *real* ib_async data classes (Trade, Fill, Execution ...), so
a wrong attribute name in the adapter fails here.  Events are simple ``+=`` callback lists."""

from __future__ import annotations

import itertools
from datetime import UTC, datetime
from typing import Any

from ib_async import (
    AccountValue,
    BarData,
    CommissionReport,
    ContractDetails,
    Execution,
    Fill,
    OrderStatus,
    PortfolioItem,
    Position,
    PriceIncrement,
    Trade,
    TradeLogEntry,
)

NOW = datetime(2026, 10, 1, 15, 0, tzinfo=UTC)


class Event:
    def __init__(self) -> None:
        self.handlers: list[Any] = []

    def __iadd__(self, handler: Any) -> Event:
        self.handlers.append(handler)
        return self

    def __isub__(self, handler: Any) -> Event:
        self.handlers.remove(handler)
        return self

    def emit(self, *args: Any) -> None:
        for handler in list(self.handlers):
            handler(*args)


class FakeIB:
    def __init__(self) -> None:
        self.errorEvent, self.disconnectedEvent = Event(), Event()
        self.execDetailsEvent, self.pendingTickersEvent = Event(), Event()
        self.connected = False
        self.connect_args: tuple[Any, ...] = ()
        self.connect_error: Exception | None = None
        self.prices: dict[str, float] = {"AAPL": 189.35, "MSFT": 410.0}
        self._trades: list[Trade] = []
        self._ids = itertools.count(100)
        self._exec = itertools.count(1)
        self.silent = False  # never acknowledge an order (PendingSubmit forever)
        self.reject_next: str | None = None
        self.calls: list[str] = []
        self.positions_list: list[Position] = []
        self.portfolio_list: list[PortfolioItem] = []
        self.summary: list[AccountValue] = [
            AccountValue("DU1", "NetLiquidation", "100000.50", "USD", ""),
            AccountValue("DU1", "TotalCashValue", "60000.25", "USD", ""),
            AccountValue("DU1", "SettledCash", "55000.25", "USD", ""),
            AccountValue("DU1", "InitMarginReq", "10000", "USD", ""),
            AccountValue("DU1", "AvailableFunds", "85000.5", "USD", ""),
            AccountValue("DU1", "BuyingPower", "340002", "USD", ""),
            AccountValue("DU1", "NetLiquidation", "88000", "EUR", ""),
        ]
        self.history_rows: list[BarData] = []
        self.marketdata: list[Any] = []
        self.what_if_change = "1234.5"

    # ------------------------------------------------------------------ connection
    def isConnected(self) -> bool:
        return self.connected

    async def connectAsync(
        self, host: str, port: int, clientId: int = 1, timeout: float = 4, readonly: bool = False
    ) -> None:
        self.connect_args = (host, port, clientId, readonly)
        if self.connect_error is not None:
            raise self.connect_error
        self.connected = True

    def disconnect(self) -> None:
        was, self.connected = self.connected, False
        if was:
            self.disconnectedEvent.emit()

    def reqMarketDataType(self, kind: int) -> None:
        self.calls.append(f"marketDataType:{kind}")

    def managedAccounts(self) -> list[str]:
        return ["DU1"]

    # ------------------------------------------------------------------ account
    async def accountSummaryAsync(self, account: str = "") -> list[AccountValue]:
        return list(self.summary)

    def positions(self) -> list[Position]:
        return list(self.positions_list)

    def portfolio(self) -> list[PortfolioItem]:
        return list(self.portfolio_list)

    # ------------------------------------------------------------------ contracts
    async def qualifyContractsAsync(self, *contracts: Any, returnAll: bool = False) -> list[Any]:
        for i, c in enumerate(contracts, start=1):
            c.conId = c.conId or 1000 + i
        return list(contracts)

    async def reqContractDetailsAsync(self, contract: Any) -> list[ContractDetails]:
        contract.conId = 4242 if contract.symbol == "AAPL" else 4243
        return [ContractDetails(contract=contract, minTick=0.01, marketRuleIds="26,26", longName=f"{contract.symbol} Inc",
                                sizeIncrement=1.0)]  # fmt: skip

    async def reqMarketRuleAsync(self, marketRuleId: int) -> list[PriceIncrement]:
        return [PriceIncrement(0.0, 0.0001), PriceIncrement(1.0, 0.01)]

    # ------------------------------------------------------------------ orders
    def trades(self) -> list[Trade]:
        return list(self._trades)

    def openTrades(self) -> list[Trade]:
        return [t for t in self._trades if not t.isDone()]

    async def reqAllOpenOrdersAsync(self) -> list[Trade]:
        self.calls.append("reqAllOpenOrders")
        return self.openTrades()

    async def reqCompletedOrdersAsync(self, apiOnly: bool) -> list[Trade]:
        self.calls.append("reqCompletedOrders")
        return [t for t in self._trades if t.isDone()]

    def placeOrder(self, contract: Any, order: Any) -> Trade:
        existing = next(
            (t for t in self._trades if t.order.orderId == order.orderId and order.orderId), None
        )
        if existing is not None:  # same orderId = modify
            existing.order = order
            self._try_fill(existing)
            return existing
        order.orderId = next(self._ids)
        self.calls.append(f"place:{order.orderRef}")
        trade = Trade(contract=contract, order=order, orderStatus=OrderStatus(orderId=order.orderId, status="PendingSubmit"),
                      fills=[], log=[], advancedError="")  # fmt: skip
        self._trades.append(trade)
        if self.silent:
            return trade
        if self.reject_next is not None:
            reason, self.reject_next = self.reject_next, None
            trade.orderStatus.status = "Inactive"
            trade.log.append(TradeLogEntry(NOW, "Inactive", reason, 201))
            self.errorEvent.emit(order.orderId, 201, reason, contract)
            return trade
        order.permId = 9000 + order.orderId
        trade.orderStatus.permId = order.permId
        trade.orderStatus.status, trade.orderStatus.remaining = "Submitted", order.totalQuantity
        trade.log.append(TradeLogEntry(NOW, "Submitted", "", 0))
        self._try_fill(trade)
        return trade

    def _try_fill(self, trade: Trade) -> None:
        price = self.prices.get(trade.contract.symbol)
        if price is None or trade.orderStatus.status != "Submitted":
            return
        buy = trade.order.action == "BUY"
        kind = trade.order.orderType
        limit = trade.order.lmtPrice
        if kind == "LMT" and not ((buy and limit >= price) or (not buy and limit <= price)):
            return
        qty = trade.order.totalQuantity
        ex = Execution(execId=f"0001.{next(self._exec)}", time=NOW, acctNumber="DU1", exchange="SMART", side="BOT" if buy else "SLD",
                       shares=qty, price=price, permId=trade.order.permId, orderId=trade.order.orderId, cumQty=qty,
                       avgPrice=price, orderRef=trade.order.orderRef)  # fmt: skip
        fill = Fill(
            trade.contract,
            ex,
            CommissionReport(execId=ex.execId, commission=1.0, currency="USD"),
            NOW,
        )
        trade.fills.append(fill)
        trade.orderStatus.status, trade.orderStatus.filled, trade.orderStatus.remaining = (
            "Filled",
            qty,
            0.0,
        )
        trade.orderStatus.avgFillPrice = price
        trade.log.append(TradeLogEntry(NOW, "Filled", "", 0))
        signed = qty if buy else -qty
        self.positions_list.append(Position("DU1", trade.contract, signed, price))
        self.execDetailsEvent.emit(trade, fill)

    def cancelOrder(self, order: Any) -> None:
        trade = next(t for t in self._trades if t.order.orderId == order.orderId)
        if not trade.isDone():
            trade.orderStatus.status = "Cancelled"
            trade.log.append(TradeLogEntry(NOW, "Cancelled", "", 0))

    async def whatIfOrderAsync(self, contract: Any, order: Any) -> Any:
        class State:
            initMarginChange = self.what_if_change
            currency = "USD"

        return State()

    async def reqExecutionsAsync(self, execFilter: Any = None) -> list[Fill]:
        self.calls.append(f"executions:{getattr(execFilter, 'time', '')}")
        return [f for t in self._trades for f in t.fills]

    # ------------------------------------------------------------------ market data
    def reqMktData(
        self,
        contract: Any,
        genericTickList: str = "",
        snapshot: bool = False,
        regulatorySnapshot: bool = False,
    ) -> Any:
        class Tick:
            pass

        t = Tick()
        t.contract, t.bid, t.ask, t.last = contract, 189.34, 189.36, 189.35  # type: ignore[attr-defined]
        t.bidSize, t.askSize, t.volume, t.time = 2.0, 3.0, 5000.0, NOW  # type: ignore[attr-defined]
        self.marketdata.append(t)
        return t

    def cancelMktData(self, contract: Any) -> None:
        self.calls.append("cancelMktData")

    async def reqHistoricalDataAsync(self, contract: Any, endDateTime: Any, durationStr: str, barSizeSetting: str, whatToShow: str,
                                     useRTH: bool, formatDate: int = 1, **_: Any) -> list[BarData]:  # fmt: skip
        self.calls.append(f"history:{durationStr}:{barSizeSetting}")
        return list(self.history_rows)
