"""Interactive Brokers adapter via ``ib_async`` (TWS / IB Gateway).

Facts from IBKR's documentation (read 2026-10-01) that shape this adapter:

* Default API ports: TWS 7496 live / 7497 paper; IB Gateway 4001 live / 4002 paper.  The socket is
  **localhost-only** here: a non-loopback host is refused unless ``allow_remote=True`` (the API has
  no encryption or per-order auth).
* TWS/Gateway restart daily (auto-restart; re-authentication once a week).  Configure the window
  with ``restart_window_utc``: orders are refused and ``health()`` flags it inside the window, and
  the OMS (single reconnect owner) reconnects afterwards.
* 50 messages/second API ceiling (we stay at 40/s).  Historical requests go through
  :class:`HistoricalPacer` (60 per 10 min, identical request 15 s apart, BID_ASK counts double).
* ``orderRef`` carries our ``client_order_id`` in full, so ``order_status`` survives restarts via
  ``reqAllOpenOrders`` + ``reqCompletedOrders``.

``ib`` can be injected (tests use a fake that drives real ``ib_async`` data classes).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from ib_async import IB, ExecutionFilter, Order

from bot.brokers.base import (
    AdapterError,
    AmbiguousError,
    BrokerOrder,
    HealthStatus,
    NotSupportedError,
    OrderChanges,
    OrderRejectedError,
    TransientError,
)
from bot.brokers.ibkr import mapping
from bot.brokers.ibkr.pacing import HistoricalPacer
from bot.brokers.ratelimit import RateLimiter, RateSpec
from bot.brokers.wire import wire_number
from bot.core.clock import Clock, SystemClock
from bot.core.enums import Capability, OrderStatus, OrderType, Side, Timeframe
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.market import Bar, Quote
from bot.core.money import Money
from bot.core.orders import AccountSummary, Fill, OrderAck, OrderRequest, Position

__all__ = ["IbkrAdapter", "RestartWindow"]

_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_PORTS = {
    ("gateway", True): 4002,
    ("gateway", False): 4001,
    ("tws", True): 7497,
    ("tws", False): 7496,
}
_OPEN = {
    OrderStatus.SUBMITTING,
    OrderStatus.ACKNOWLEDGED,
    OrderStatus.PARTIALLY_FILLED,
    OrderStatus.UNKNOWN,
}


class RestartWindow:
    """A daily maintenance window in UTC, e.g. ``RestartWindow(time(4, 45), timedelta(minutes=15))``
    (starts 04:45 UTC, lasts 15 minutes)."""

    def __init__(self, start: time, duration: timedelta) -> None:
        self.start, self.duration = start, duration

    def contains(self, now: datetime) -> bool:
        now = now.astimezone(UTC)
        begin = datetime.combine(now.date(), self.start, tzinfo=UTC)
        for shift in (-1, 0):  # a window may span midnight
            s = begin + timedelta(days=shift)
            if s <= now < s + self.duration:
                return True
        return False


class IbkrAdapter:
    name = "ibkr"
    capabilities = frozenset(
        {
            Capability.EQUITY,
            Capability.ETF,
            Capability.OPTIONS,
            Capability.FUTURES,
            Capability.FX,
            Capability.CRYPTO,
            Capability.SHORTING,
            Capability.BRACKET,
            Capability.OCO,
            Capability.TRAILING,
            Capability.ICEBERG,
            Capability.PAPER,
            Capability.FRACTIONAL,
        }
    )

    def __init__(
        self,
        *,
        ib: Any | None = None,
        host: str = "127.0.0.1",
        port: int | None = None,
        client_id: int = 1,
        paper: bool = True,
        app: str = "gateway",
        allow_remote: bool = False,
        universe: list[Instrument] | None = None,
        restart_window_utc: RestartWindow | None = None,
        clock: Clock | None = None,
        ack_timeout: timedelta = timedelta(seconds=5),
        pacer: HistoricalPacer | None = None,
        limiter: RateLimiter | None = None,
        market_data_type: int = 1,
    ) -> None:
        if host not in _LOOPBACK and not allow_remote:
            raise AdapterError(
                f"IBKR host {host!r} is not loopback; the TWS API socket must stay local"
            )
        if ib is None:
            ib = IB()
        self._ib: Any = ib
        self._host, self._client_id, self.paper = host, client_id, paper
        self._port = port or _PORTS[(app, paper)]
        self._universe = list(universe or [])
        self._restart = restart_window_utc
        self._clock: Clock = clock or SystemClock()
        self._ack_timeout = ack_timeout
        self._pacer = pacer or HistoricalPacer()
        self._limiter = limiter or RateLimiter({"default": RateSpec(Decimal(40), 40)})
        self._market_data_type = market_data_type
        self._connected = False
        self._specs: dict[str, InstrumentSpec] = {}
        self._contracts: dict[str, Any] = {}  # key -> qualified IB contract
        self._multipliers: dict[str, Decimal] = {}
        self._errors: dict[int, str] = {}  # orderId -> last error text
        self._ib.errorEvent += self._on_error
        self._ib.disconnectedEvent += self._on_disconnect

    # ------------------------------------------------------------------ plumbing
    def _on_error(self, req_id: int, code: int, message: str, contract: Any = None) -> None:
        if req_id >= 0:
            self._errors[req_id] = f"{code}: {message}"

    def _on_disconnect(self) -> None:
        self._connected = False

    def client_ref(self, client_order_id: str) -> str:
        return client_order_id

    def in_restart_window(self) -> bool:
        return bool(self._restart and self._restart.contains(self._clock.now()))

    async def _call(self, awaitable: Any) -> Any:
        await self._limiter.acquire()
        return await awaitable

    def _require(self, *, orders: bool = False) -> None:
        if not (self._connected and self._ib.isConnected()):
            raise TransientError("ibkr is not connected")
        if orders and self.in_restart_window():
            raise TransientError("IB Gateway is inside its daily restart window")

    # ------------------------------------------------------------------ connection / health
    async def connect(self) -> None:
        if self.in_restart_window():
            raise TransientError("IB Gateway is inside its daily restart window; retry after it")
        try:
            await self._ib.connectAsync(
                self._host, self._port, clientId=self._client_id, timeout=10, readonly=False
            )
        except (OSError, TimeoutError) as exc:
            raise TransientError(
                f"cannot reach IB at {self._host}:{self._port}: {type(exc).__name__}"
            ) from exc
        self._ib.reqMarketDataType(self._market_data_type)
        self._connected = True

    async def disconnect(self) -> None:
        self._ib.disconnect()
        self._connected = False

    async def health(self) -> HealthStatus:
        now = self._clock.now()
        window = self.in_restart_window()
        up = self._connected and bool(self._ib.isConnected())
        env = "paper" if self.paper else "LIVE"
        detail = ("connected" if up else "disconnected") + f" ({env} {self._host}:{self._port})"
        if window:
            detail += "; inside the daily restart window"
        return HealthStatus(
            ok=up and not window, detail=detail, checked_at=now, restart_window=window
        )

    # ------------------------------------------------------------------ account
    async def account_summary(self) -> AccountSummary:
        self._require()
        rows = await self._call(self._ib.accountSummaryAsync())
        values: dict[str, tuple[Decimal, str]] = {}
        for row in rows:
            if row.tag in (
                "NetLiquidation",
                "TotalCashValue",
                "BuyingPower",
                "InitMarginReq",
                "AvailableFunds",
                "SettledCash",
            ):
                amount = mapping.dec(row.value)
                if amount is not None and row.currency:
                    values.setdefault(row.tag, (amount, row.currency))
        if "NetLiquidation" not in values:
            raise AdapterError("IBKR returned no NetLiquidation value")
        equity, ccy = values["NetLiquidation"]
        cash = values.get("TotalCashValue", (Decimal(0), ccy))[0]
        settled = values.get("SettledCash")
        unsettled = Money(amount=cash - settled[0], currency=ccy) if settled else None
        margin = values.get("InitMarginReq", (Decimal(0), ccy))[0]
        avail = values.get("AvailableFunds", (max(Decimal(0), equity - margin), ccy))[0]
        bp = values.get("BuyingPower")
        return AccountSummary(
            account_id=(self._ib.managedAccounts() or ["ibkr"])[0],
            broker=self.name,
            equity=Money(amount=equity, currency=ccy),
            cash=Money(amount=cash, currency=ccy),
            margin_used=Money(amount=margin, currency=ccy),
            margin_available=Money(amount=avail, currency=ccy),
            unsettled_cash=unsettled,
            buying_power=Money(amount=bp[0], currency=ccy) if bp else None,
            as_of=self._clock.now(),
        )

    async def positions(self) -> list[Position]:
        self._require()
        marks = {p.contract.conId: mapping.dec(p.marketPrice) for p in self._ib.portfolio()}
        out: list[Position] = []
        for pos in self._ib.positions():
            qty = mapping.dec(pos.position)
            if not qty:
                continue
            inst = mapping.instrument_for(pos.contract)
            multiplier = mapping.dec(pos.contract.multiplier or "1") or Decimal(1)
            avg = (
                mapping.dec(pos.avgCost) or Decimal(0)
            ) / multiplier  # IB's avgCost includes the multiplier
            out.append(
                Position(
                    instrument=inst,
                    quantity=qty,
                    avg_price=avg,
                    mark_price=marks.get(pos.contract.conId),
                    broker=self.name,
                    account_id=str(pos.account),
                    updated_at=self._clock.now(),
                )
            )
        return out

    # ------------------------------------------------------------------ contracts / master
    async def _contract(self, inst: Instrument) -> Any:
        known = self._contracts.get(inst.key)
        if known is not None:
            return known
        multiplier = self._specs[inst.key].multiplier if inst.key in self._specs else Decimal(1)
        contract = mapping.contract_for(inst, multiplier)
        qualified = await self._call(self._ib.qualifyContractsAsync(contract))
        if not qualified or qualified[0] is None:
            raise OrderRejectedError(f"IBKR could not qualify {inst.key}", "NO_CONTRACT")
        self._contracts[inst.key] = qualified[0]
        return qualified[0]

    async def instrument_master(self) -> list[InstrumentSpec]:
        """IBKR has no daily instrument file: specs are built from contract details for the
        configured ``universe`` (tick table from the exchange's market rule)."""
        self._require()
        today = self._clock.now().date()
        specs: list[InstrumentSpec] = []
        for inst in self._universe:
            details = await self._call(self._ib.reqContractDetailsAsync(mapping.contract_for(inst)))
            if not details:
                continue
            d = details[0]
            self._contracts[inst.key] = d.contract
            rule_ids = [
                int(x) for x in str(d.marketRuleIds or "").split(",") if x.strip().isdigit()
            ]
            increments = (
                await self._call(self._ib.reqMarketRuleAsync(rule_ids[0])) if rule_ids else None
            )
            table = mapping.tick_table_from_rule(increments, mapping.dec(d.minTick))
            multiplier = mapping.dec(d.contract.multiplier or "1") or Decimal(1)
            size_inc = mapping.dec(d.sizeIncrement)
            fractional = size_inc is not None and size_inc < 1
            specs.append(
                InstrumentSpec(
                    instrument=inst,
                    name=d.longName or None,
                    tokens={mapping.BROKER: str(d.contract.conId)},
                    lot_size=size_inc if (fractional and size_inc is not None) else Decimal(1),
                    qty_step=size_inc if fractional else None,
                    allows_fractional=fractional,
                    multiplier=multiplier,
                    tick_table=table,
                    allows_short=True,
                    as_of=today,
                    source=mapping.BROKER,
                )
            )
        self._specs = {s.key: s for s in specs}
        return specs

    # ------------------------------------------------------------------ orders
    def _build_order(self, req: OrderRequest) -> Order:
        order = Order(
            action=req.side.value,
            totalQuantity=wire_number(req.quantity),
            orderType=mapping.order_type_for(req.order_type),
            tif=mapping.tif_for(req.time_in_force),
            orderRef=req.client_order_id,
            transmit=True,
        )
        if req.limit_price is not None:
            order.lmtPrice = wire_number(req.limit_price)
        if req.stop_price is not None:
            order.auxPrice = wire_number(req.stop_price)
        if req.order_type is OrderType.TRAILING_STOP:
            order.auxPrice = wire_number(req.trail_amount or 0)
        return order

    def _find_trade(self, broker_order_id: str) -> Any | None:
        for trade in self._ib.trades():
            if broker_order_id in (str(trade.order.orderId), str(trade.order.permId)):
                return trade
        return None

    def _find_by_ref(self, ref: str) -> Any | None:
        matches = [t for t in self._ib.trades() if t.order.orderRef == ref]
        return matches[-1] if matches else None

    async def place_order(self, req: OrderRequest) -> OrderAck:
        self._require(orders=True)
        contract = await self._contract(req.instrument)
        order = self._build_order(req)  # NotSupportedError before anything is sent
        if self._find_by_ref(req.client_order_id) is not None:
            raise OrderRejectedError(f"order {req.client_order_id} already exists", "DUPLICATE")
        await self._limiter.acquire()
        trade = self._ib.placeOrder(contract, order)
        # IB answers asynchronously: wait for the first definite state.
        deadline = self._clock.now() + self._ack_timeout
        while (
            trade.orderStatus.status in ("PendingSubmit", "ApiPending", "") and not trade.isDone()
        ):
            if self._clock.now() >= deadline:
                raise AmbiguousError(
                    "IBKR did not acknowledge the order in time; query order_status before retrying"
                )
            await asyncio.sleep(0.01)
        if (
            trade.orderStatus.status in ("Inactive", "ValidationError", "Cancelled", "ApiCancelled")
            and not trade.fills
        ):
            raise OrderRejectedError(
                self._reject_reason(trade) or "order rejected by IBKR", "IB_REJECT"
            )
        return OrderAck(
            client_order_id=req.client_order_id,
            broker_order_id=str(trade.order.permId or trade.order.orderId),
            status=self._status(trade),
            received_at=self._clock.now(),
        )

    def _reject_reason(self, trade: Any) -> str | None:
        if trade.order.orderId in self._errors:
            return self._errors[trade.order.orderId]
        for entry in reversed(trade.log):
            if entry.message:
                return str(entry.message)
        return None

    async def modify_order(self, broker_order_id: str, changes: OrderChanges) -> OrderAck:
        self._require(orders=True)
        trade = self._find_trade(broker_order_id)
        if trade is None or trade.isDone():
            raise OrderRejectedError("order is not modifiable", "NOT_MODIFIABLE")
        if changes.order_type is not None:
            raise NotSupportedError("IBKR cannot change the order type; cancel and replace")
        if changes.quantity is not None:
            trade.order.totalQuantity = wire_number(changes.quantity)
        if changes.limit_price is not None:
            trade.order.lmtPrice = wire_number(changes.limit_price)
        if changes.stop_price is not None:
            trade.order.auxPrice = wire_number(changes.stop_price)
        if changes.time_in_force is not None:
            trade.order.tif = mapping.tif_for(changes.time_in_force)
        await self._limiter.acquire()
        updated = self._ib.placeOrder(trade.contract, trade.order)  # same orderId = modify
        return OrderAck(
            client_order_id=str(trade.order.orderRef),
            broker_order_id=broker_order_id,
            status=self._status(updated),
            received_at=self._clock.now(),
        )

    async def cancel_order(self, broker_order_id: str) -> None:
        self._require(orders=True)
        trade = self._find_trade(broker_order_id)
        if trade is None:
            raise OrderRejectedError("unknown order", "UNKNOWN_ORDER")
        await self._limiter.acquire()
        self._ib.cancelOrder(trade.order)

    def _status(self, trade: Any) -> OrderStatus:
        s = trade.orderStatus
        return mapping.status_for(
            s.status, mapping.dec(s.filled) or Decimal(0), mapping.dec(s.remaining) or Decimal(0)
        )

    def _to_broker_order(self, trade: Any) -> BrokerOrder:
        o, s = trade.order, trade.orderStatus
        filled = mapping.dec(s.filled) or Decimal(0)
        remaining = mapping.dec(s.remaining) or Decimal(0)
        status = self._status(trade)
        qty = (
            filled + remaining
            if (filled + remaining) > 0
            else (mapping.dec(o.totalQuantity) or Decimal(1))
        )
        stamp = trade.log[-1].time if trade.log else self._clock.now()
        return BrokerOrder(
            client_order_id=o.orderRef or None,
            client_ref=o.orderRef or None,
            broker_order_id=str(o.permId or o.orderId),
            status=status,
            instrument_key=mapping.instrument_for(trade.contract).key,
            side=Side(str(o.action).upper()),
            order_type=mapping.order_type_back(str(o.orderType)),
            quantity=qty,
            filled_quantity=filled,
            avg_fill_price=mapping.dec(s.avgFillPrice) if filled else None,
            limit_price=mapping.dec(o.lmtPrice) if str(o.orderType) in ("LMT", "STP LMT") else None,
            stop_price=mapping.dec(o.auxPrice) if str(o.orderType) in ("STP", "STP LMT") else None,
            time_in_force=mapping.tif_back(str(o.tif)),
            reject_reason=self._reject_reason(trade) if status is OrderStatus.REJECTED else None,
            updated_at=mapping.utc(stamp),
            raw_status=s.status,
        )

    async def _refresh(self) -> None:
        """Pull other sessions' orders too (restart recovery): open and today's completed."""
        await self._call(self._ib.reqAllOpenOrdersAsync())
        await self._call(self._ib.reqCompletedOrdersAsync(False))

    async def open_orders(self) -> list[BrokerOrder]:
        self._require()
        await self._refresh()
        return [
            o
            for o in (self._to_broker_order(t) for t in self._ib.openTrades())
            if o.status in _OPEN
        ]

    async def order_status(self, client_order_id: str) -> BrokerOrder | None:
        self._require()
        await self._refresh()
        trade = self._find_by_ref(client_order_id)
        return self._to_broker_order(trade) if trade is not None else None

    # ------------------------------------------------------------------ fills
    def _fill(self, ib_fill: Any) -> Fill:
        ex = ib_fill.execution
        report = ib_fill.commissionReport
        fees = None
        if report is not None and mapping.dec(report.commission) is not None and report.currency:
            fees = Money(
                amount=mapping.dec(report.commission) or Decimal(0), currency=report.currency
            )
        qty = mapping.dec(ex.shares) or Decimal(0)
        return Fill(
            fill_id=str(ex.execId),
            broker=self.name,
            client_order_id=ex.orderRef or None,
            broker_order_id=str(ex.permId or ex.orderId),
            instrument_key=mapping.instrument_for(ib_fill.contract).key,
            side=mapping.side_for(ex.side),
            quantity=qty,
            price=mapping.dec(ex.price) or Decimal(0),
            fees=fees,
            exchange_ts=mapping.utc(ex.time),
            receive_ts=self._clock.now(),
        )

    async def executions_since(self, since: datetime) -> list[Fill]:
        self._require()
        flt = ExecutionFilter(time=since.astimezone(UTC).strftime("%Y%m%d %H:%M:%S") + " UTC")
        fills = await self._call(self._ib.reqExecutionsAsync(flt))
        return [self._fill(f) for f in fills]

    async def stream_fills(self) -> AsyncIterator[Fill]:
        """Executions as they happen.  Raises ``TransientError`` if the connection drops; the OMS
        reconnects and calls ``executions_since`` to recover anything missed."""
        self._require()
        queue: asyncio.Queue[Any] = asyncio.Queue()

        def on_exec(_trade: Any, ib_fill: Any) -> None:
            queue.put_nowait(ib_fill)

        def on_drop() -> None:
            queue.put_nowait(TransientError("ibkr connection dropped"))

        self._ib.execDetailsEvent += on_exec
        self._ib.disconnectedEvent += on_drop
        try:
            while True:
                item = await queue.get()
                if isinstance(item, Exception):
                    raise item
                yield self._fill(item)
        finally:
            self._ib.execDetailsEvent -= on_exec
            self._ib.disconnectedEvent -= on_drop

    # ------------------------------------------------------------------ market data
    async def stream_quotes(self, instruments: list[Instrument]) -> AsyncIterator[Quote]:
        self._require()
        wanted: dict[int, Instrument] = {}
        tickers = []
        for inst in instruments:
            contract = await self._contract(inst)
            tickers.append(self._ib.reqMktData(contract, "", False, False))
            wanted[id(tickers[-1])] = inst
        queue: asyncio.Queue[Any] = asyncio.Queue()

        def on_tickers(batch: Any) -> None:
            for ticker in batch:
                if id(ticker) in wanted:
                    queue.put_nowait(ticker)

        self._ib.pendingTickersEvent += on_tickers
        try:
            while True:
                t = await queue.get()
                bid, ask, last = mapping.dec(t.bid), mapping.dec(t.ask), mapping.dec(t.last)
                if bid is None and ask is None and last is None:
                    continue
                stamp = mapping.utc(t.time) if t.time else self._clock.now()
                yield Quote(
                    instrument_key=wanted[id(t)].key,
                    bid=bid,
                    ask=ask,
                    last=last,
                    bid_size=mapping.dec(t.bidSize),
                    ask_size=mapping.dec(t.askSize),
                    volume=mapping.dec(t.volume),
                    exchange_ts=stamp,
                    receive_ts=self._clock.now(),
                )
        finally:
            self._ib.pendingTickersEvent -= on_tickers
            for t in tickers:
                self._ib.cancelMktData(t.contract)

    async def history(
        self, inst: Instrument, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        """Bars in ``[start, end)``, chunked per IB's span limits and paced (bug class #16)."""
        self._require()
        span_days = mapping.SPAN_DAYS[tf]
        if span_days == 0:
            raise NotSupportedError("1-second bars are not supported")
        contract = await self._contract(inst)
        bars: dict[datetime, Bar] = {}
        cursor = end
        now = self._clock.now()
        while cursor > start:
            days = min(span_days, max(1, (cursor - start).days + 1))
            request_key = f"{inst.key}|{tf.value}|{cursor.isoformat()}|{days}"
            await self._pacer.acquire(request_key, inst.key)
            rows = await self._call(
                self._ib.reqHistoricalDataAsync(
                    contract, cursor, f"{days} D", mapping.bar_size(tf), "TRADES", False, 2
                )
            )
            for r in rows:
                ts = mapping.utc(r.date)
                o, h, lo, c = (mapping.dec(x) for x in (r.open, r.high, r.low, r.close))
                if (
                    o is not None
                    and h is not None
                    and lo is not None
                    and c is not None
                    and (start <= ts < end)
                ):
                    bars[ts] = Bar(
                        instrument_key=inst.key,
                        timeframe=tf,
                        open=o,
                        high=h,
                        low=lo,
                        close=c,
                        volume=mapping.dec(r.volume) or Decimal(0),
                        exchange_ts=ts,
                        receive_ts=now,
                    )
            cursor -= timedelta(days=days)
        return [bars[k] for k in sorted(bars)]

    async def what_if_margin(self, req: OrderRequest) -> Money | None:
        """IBKR's own margin estimate for ``req`` (feeds the Risk Engine's margin check)."""
        self._require()
        contract = await self._contract(req.instrument)
        state = await self._call(self._ib.whatIfOrderAsync(contract, self._build_order(req)))
        change = mapping.dec(getattr(state, "initMarginChange", None))
        ccy = getattr(state, "currency", None) or req.instrument.currency
        return Money(amount=abs(change), currency=ccy) if change is not None else None
