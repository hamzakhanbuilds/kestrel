"""An in-memory broker that simulates fills: the PAPER fallback for brokers without a sandbox, the
reference adapter for the contract suite, and the engine behind OMS crash/timeout tests.

It deliberately behaves like a *real* broker at the edges that matter for OMS safety:

* a duplicate ``client_order_id`` is rejected (real brokers do not silently de-duplicate);
* ``fail_after_accept`` makes ``place_order`` raise ``AmbiguousError`` **after** the order was
  accepted (the classic duplicate-order trap);
* ``disconnect()`` makes every call raise ``TransientError`` until ``connect()``;
* fills can arrive in fragments (``partial_fill_steps``) and while "disconnected", so recovery from
  the execution history can be tested.

Matching: MARKET fills at the far touch (ask for buys, bid for sells) plus optional slippage; LIMIT
fills immediately if marketable (at the touch: price improvement) else rests and fills when the
quote crosses; STOP triggers when the last price trades through and then fills as a market order.
Richer fill models (queue position, volume slippage) live in ``bot.backtest``.
"""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

from bot.brokers.base import (
    AmbiguousError,
    BrokerOrder,
    HealthStatus,
    OrderChanges,
    OrderRejectedError,
    TransientError,
)
from bot.core.clock import Clock, SystemClock
from bot.core.decimals import ZERO, floor_to_multiple
from bot.core.enums import Capability, OrderStatus, OrderType, Side, Timeframe
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.market import Bar, Quote
from bot.core.money import Money
from bot.core.options import OptionChain
from bot.core.orders import AccountSummary, Fill, OrderAck, OrderRequest, Position

__all__ = ["PaperBroker"]

_ACTIVE = (OrderStatus.ACKNOWLEDGED, OrderStatus.PARTIALLY_FILLED)


@dataclass
class _Rec:
    request: OrderRequest
    broker_order_id: str
    quantity: Decimal
    status: OrderStatus = OrderStatus.ACKNOWLEDGED
    filled: Decimal = ZERO
    notional: Decimal = ZERO
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    triggered: bool = False
    updated_at: datetime | None = None
    reject_reason: str | None = None

    @property
    def avg(self) -> Decimal | None:
        return self.notional / self.filled if self.filled else None


@dataclass
class PaperBroker:
    name: str = "paper"
    currency: str = "USD"
    starting_cash: Decimal = Decimal(100_000)
    clock: Clock = field(default_factory=SystemClock)
    specs: dict[str, InstrumentSpec] = field(default_factory=dict)
    slippage: Decimal = ZERO  # fraction of price, e.g. Decimal("0.0005") = 5 bp
    partial_fill_steps: int = 1  # split each fill into this many fragments
    capabilities: frozenset[Capability] = frozenset(
        {
            Capability.EQUITY,
            Capability.ETF,
            Capability.FUTURES,
            Capability.SHORTING,
            Capability.PAPER,
            Capability.FRACTIONAL,
        }
    )

    def __post_init__(self) -> None:
        self.cash = self.starting_cash
        self.connected = False
        self.fail_after_accept = (
            0  # next N place_order calls are accepted, then raise AmbiguousError
        )
        self.fail_before_accept = 0  # next N place_order calls raise TransientError (nothing sent)
        self.reject_next: str | None = None
        self.history_bars: dict[str, list[Bar]] = {}
        self.option_chains: dict[str, OptionChain] = {}  # underlying symbol -> chain (tests, demos)
        self._orders: dict[str, _Rec] = {}
        self._by_client: dict[str, str] = {}
        self._quotes: dict[str, Quote] = {}
        self._positions: dict[str, tuple[Decimal, Decimal]] = {}  # key -> (signed qty, avg price)
        self._fills: list[Fill] = []
        self._fill_q: asyncio.Queue[Fill] = asyncio.Queue()
        self._quote_q: asyncio.Queue[Quote] = asyncio.Queue()
        self._ids = itertools.count(1)
        self._exec_ids = itertools.count(1)
        self.calls: list[str] = []  # audit of calls, for tests

    def client_ref(self, client_order_id: str) -> str:
        return client_order_id

    # ------------------------------------------------------------------ connection
    async def connect(self) -> None:
        self.connected = True

    async def disconnect(self) -> None:
        self.connected = False

    def _require(self) -> None:
        if not self.connected:
            raise TransientError(f"{self.name} is not connected")

    async def health(self) -> HealthStatus:
        return HealthStatus(
            ok=self.connected,
            detail="connected" if self.connected else "disconnected",
            checked_at=self.clock.now(),
            latency_ms=Decimal(1),
        )

    # ------------------------------------------------------------------ market input (simulation)
    async def option_chain(
        self, underlying: str, *, expiry_from: date, expiry_to: date
    ) -> OptionChain:
        """The chain a test or demo loaded, within the window; an unknown underlying has none."""
        chain = self.option_chains.get(underlying)
        if chain is None:
            return OptionChain(underlying, self.clock.now(), ())
        keep = tuple(
            q
            for q in chain.quotes
            if q.spec.instrument.expiry is not None
            and expiry_from <= q.spec.instrument.expiry <= expiry_to
        )
        return OptionChain(underlying, chain.as_of, keep)

    def set_quote(self, quote: Quote) -> None:
        self._quotes[quote.instrument_key] = quote
        self._quote_q.put_nowait(quote)
        for rec in list(self._orders.values()):
            if rec.status in _ACTIVE and rec.request.instrument.key == quote.instrument_key:
                self._match(rec)

    def quote(self, key: str) -> Quote | None:
        return self._quotes.get(key)

    # ------------------------------------------------------------------ account
    def _mark(self, key: str, fallback: Decimal) -> Decimal:
        q = self._quotes.get(key)
        ref = q.reference_price if q else None
        return ref if ref is not None else fallback

    def _position_value(self, key: str, qty: Decimal, avg: Decimal) -> Decimal:
        spec = self.specs.get(key)
        multiplier = spec.multiplier if spec else Decimal(1)
        return qty * self._mark(key, avg) * multiplier

    async def account_summary(self) -> AccountSummary:
        self._require()
        values = [self._position_value(k, q, a) for k, (q, a) in self._positions.items()]
        equity = self.cash + sum(values, ZERO)
        used = sum((abs(v) for v in values), ZERO)
        ccy = self.currency
        return AccountSummary(
            account_id="paper-1",
            broker=self.name,
            equity=Money(amount=equity, currency=ccy),
            cash=Money(amount=self.cash, currency=ccy),
            margin_used=Money(amount=used, currency=ccy),
            margin_available=Money(amount=max(ZERO, equity - used), currency=ccy),
            unsettled_cash=Money.zero(ccy),
            as_of=self.clock.now(),
        )

    async def positions(self) -> list[Position]:
        self._require()
        out: list[Position] = []
        for key, (qty, avg) in self._positions.items():
            if qty == 0:
                continue
            out.append(
                Position(
                    instrument=self.specs[key].instrument,
                    quantity=qty,
                    avg_price=avg,
                    mark_price=self._mark(key, avg),
                    broker=self.name,
                    account_id="paper-1",
                    updated_at=self.clock.now(),
                )
            )
        return out

    # ------------------------------------------------------------------ orders
    def _to_broker_order(self, rec: _Rec) -> BrokerOrder:
        r = rec.request
        return BrokerOrder(
            client_order_id=r.client_order_id,
            client_ref=r.client_order_id,
            broker_order_id=rec.broker_order_id,
            status=rec.status,
            instrument_key=r.instrument.key,
            side=r.side,
            order_type=r.order_type,
            quantity=rec.quantity,
            filled_quantity=rec.filled,
            avg_fill_price=rec.avg,
            limit_price=rec.limit_price,
            stop_price=rec.stop_price,
            time_in_force=r.time_in_force,
            reject_reason=rec.reject_reason,
            updated_at=rec.updated_at or self.clock.now(),
            raw_status=rec.status.value,
        )

    async def open_orders(self) -> list[BrokerOrder]:
        self._require()
        return [self._to_broker_order(r) for r in self._orders.values() if r.status in _ACTIVE]

    async def order_status(self, client_order_id: str) -> BrokerOrder | None:
        self._require()
        broker_id = self._by_client.get(client_order_id)
        return self._to_broker_order(self._orders[broker_id]) if broker_id else None

    async def place_order(self, req: OrderRequest) -> OrderAck:
        self._require()
        self.calls.append(f"place:{req.client_order_id}")
        if self.fail_before_accept > 0:
            self.fail_before_accept -= 1
            raise TransientError("connection refused")
        if self.reject_next is not None:
            reason, self.reject_next = self.reject_next, None
            raise OrderRejectedError(reason, "SIM_REJECT")
        if req.client_order_id in self._by_client:
            raise OrderRejectedError(
                f"duplicate client_order_id {req.client_order_id}", "DUPLICATE"
            )
        spec = self.specs.get(req.instrument.key)
        if spec is None:
            raise OrderRejectedError(
                f"unknown instrument {req.instrument.key}", "UNKNOWN_INSTRUMENT"
            )
        if floor_to_multiple(req.quantity, spec.quantity_step) != req.quantity:
            raise OrderRejectedError("quantity is not a multiple of the lot size", "LOT_SIZE")
        broker_id = f"{self.name}-{next(self._ids)}"
        rec = _Rec(
            req,
            broker_id,
            quantity=req.quantity,
            limit_price=req.limit_price,
            stop_price=req.stop_price,
            updated_at=self.clock.now(),
        )
        self._orders[broker_id] = rec
        self._by_client[req.client_order_id] = broker_id
        self._match(rec)
        if self.fail_after_accept > 0:
            self.fail_after_accept -= 1
            raise AmbiguousError("timed out waiting for the broker's response")
        return OrderAck(
            client_order_id=req.client_order_id,
            broker_order_id=broker_id,
            status=rec.status,
            received_at=self.clock.now(),
        )

    async def modify_order(self, broker_order_id: str, changes: OrderChanges) -> OrderAck:
        self._require()
        rec = self._orders.get(broker_order_id)
        if rec is None or rec.status not in _ACTIVE:
            raise OrderRejectedError("order is not modifiable", "NOT_MODIFIABLE")
        if changes.quantity is not None:
            if changes.quantity < rec.filled:
                raise OrderRejectedError("quantity below the filled quantity", "BAD_QTY")
            rec.quantity = changes.quantity
        if changes.limit_price is not None:
            rec.limit_price = changes.limit_price
        if changes.stop_price is not None:
            rec.stop_price = changes.stop_price
        rec.updated_at = self.clock.now()
        self._match(rec)
        return OrderAck(
            client_order_id=rec.request.client_order_id,
            broker_order_id=rec.broker_order_id,
            status=rec.status,
            received_at=self.clock.now(),
        )

    async def cancel_order(self, broker_order_id: str) -> None:
        self._require()
        rec = self._orders.get(broker_order_id)
        if rec is None:
            raise OrderRejectedError("unknown order", "UNKNOWN_ORDER")
        if rec.status in _ACTIVE:
            rec.status, rec.updated_at = OrderStatus.CANCELLED, self.clock.now()

    # ------------------------------------------------------------------ matching
    def _match(self, rec: _Rec) -> None:
        q = self._quotes.get(rec.request.instrument.key)
        if q is None:
            return
        buy = rec.request.side is Side.BUY
        bid = q.bid if q.bid is not None else q.last
        ask = q.ask if q.ask is not None else q.last
        if bid is None or ask is None:
            return
        otype = rec.request.order_type
        if otype in (OrderType.STOP, OrderType.STOP_LIMIT) and not rec.triggered:
            last = q.last if q.last is not None else (ask if buy else bid)
            if rec.stop_price is None:
                return
            if (buy and last >= rec.stop_price) or (not buy and last <= rec.stop_price):
                rec.triggered = True
            else:
                return
        touch = ask if buy else bid
        price: Decimal | None
        if otype is OrderType.MARKET or (otype is OrderType.STOP and rec.triggered):
            price = touch * (1 + self.slippage) if buy else touch * (1 - self.slippage)
        else:
            limit = rec.limit_price
            if limit is None:
                return
            marketable = limit >= touch if buy else limit <= touch
            price = touch if marketable else None
        if price is not None:
            self._fill(rec, price)

    def _fill(self, rec: _Rec, price: Decimal) -> None:
        remaining = rec.quantity - rec.filled
        steps = max(1, self.partial_fill_steps)
        step = self.specs[rec.request.instrument.key].quantity_step
        chunk = floor_to_multiple(remaining / steps, step) or remaining
        for i in range(steps):
            if remaining <= 0:
                break
            qty = remaining if i == steps - 1 else min(chunk, remaining)
            self._apply_fill(rec, qty, price)
            remaining -= qty

    def _apply_fill(self, rec: _Rec, qty: Decimal, price: Decimal) -> None:
        req, now = rec.request, self.clock.now()
        rec.filled += qty
        rec.notional += qty * price
        rec.status = (
            OrderStatus.FILLED if rec.filled >= rec.quantity else OrderStatus.PARTIALLY_FILLED
        )
        rec.updated_at = now
        signed = qty if req.side is Side.BUY else -qty
        key = req.instrument.key
        spec = self.specs[key]
        old_q, old_avg = self._positions.get(key, (ZERO, ZERO))
        new_q = old_q + signed
        if old_q == 0 or (old_q > 0) == (signed > 0):
            new_avg = (abs(old_q) * old_avg + qty * price) / abs(new_q)
        elif new_q == 0:
            new_avg = ZERO
        elif (new_q > 0) == (old_q > 0):
            new_avg = old_avg  # partially closed: the average of what remains is unchanged
        else:
            new_avg = price  # flipped through zero: the remainder opened at this price
        self._positions[key] = (new_q, new_avg)
        fee = self._fee(qty, price, spec)
        self.cash -= signed * price * spec.multiplier + (fee.amount if fee else ZERO)
        fill = Fill(
            fill_id=f"{self.name}-x{next(self._exec_ids)}",
            broker=self.name,
            client_order_id=req.client_order_id,
            broker_order_id=rec.broker_order_id,
            instrument_key=key,
            side=req.side,
            quantity=qty,
            price=price,
            fees=fee,
            exchange_ts=now,
            receive_ts=now,
        )
        self._fills.append(fill)
        self._fill_q.put_nowait(fill)

    def _fee(self, qty: Decimal, price: Decimal, spec: InstrumentSpec) -> Money | None:
        """What a fill costs.  The plain simulator charges nothing."""
        return None

    # ------------------------------------------------------------------ streams / history / master
    async def executions_since(self, since: datetime) -> list[Fill]:
        """Execution history: used to recover fills missed while disconnected."""
        self._require()
        return [f for f in self._fills if f.exchange_ts >= since]

    async def stream_fills(self) -> AsyncIterator[Fill]:
        while True:
            yield await self._fill_q.get()

    async def stream_quotes(self, instruments: list[Instrument]) -> AsyncIterator[Quote]:
        wanted = {i.key for i in instruments}
        while True:
            q = await self._quote_q.get()
            if q.instrument_key in wanted:
                yield q

    async def history(
        self, inst: Instrument, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        self._require()
        bars = self.history_bars.get(inst.key, [])
        return [b for b in bars if b.timeframe is tf and start <= b.exchange_ts < end]

    async def instrument_master(self) -> list[InstrumentSpec]:
        self._require()
        return list(self.specs.values())
