"""OANDA v20 adapter: spot FX (currency pairs), practice and live.

Docs read 2026-10-01 (developer.oanda.com/rest-live-v20): order, account, position, pricing,
transaction and primitives pages.  Facts used:

* Hosts: ``api-fxpractice.oanda.com`` (practice) and ``api-fxtrade.oanda.com`` (live); bearer
  token.
* Every decimal is a **string**; we ask for RFC3339 timestamps explicitly
  (``Accept-Datetime-Format``).
* ``POST /v3/accounts/{id}/orders`` takes ``{"order": {...}}`` with signed ``units`` (negative =
  sell), ``clientExtensions.id`` (our reference) and ``positionFill`` (``REDUCE_ONLY`` for
  reduce-only exits). 201 carries ``orderCreateTransaction`` plus a fill or cancel transaction
  when it resolved at once; 400 carries ``orderRejectTransaction`` with a ``rejectReason``.
* ``GET .../orders/@{clientID}`` looks an order up by our reference.  Replace is
  ``PUT .../orders/{id}`` and creates a **new** order id (cancel + create).
* Rate guidance: 100 requests/second on persistent connections and 2 new connections/second; we
  use one persistent client at 20/s.
* Positions come as separate ``long`` / ``short`` sides (short units are negative).

UNVERIFIED against a real practice account (the pages did not show it): the maximum length of
``clientExtensions.id``, the candles endpoint (page 404'd; parameters from the adapter author's
knowledge), ``replacedByOrderID``/``replacesOrderID`` field names, whether ``type`` filters
``transactions/sinceid``, and partial-fill behaviour of IOC orders.  Run the contract suite
against a practice account before relying on any of them.

Scope: currency pairs only.  CFDs and metals are skipped; no stop-limit (OANDA has none), trailing
or bracket orders (the OMS places stops itself); hedged long+short on one instrument is refused.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx

from bot.brokers.base import (
    AdapterError,
    AuthError,
    BrokerOrder,
    HealthStatus,
    NotSupportedError,
    OrderChanges,
    OrderRejectedError,
    TransientError,
)
from bot.brokers.http import RestClient
from bot.brokers.oanda import mapping
from bot.brokers.ratelimit import RateLimiter, RateSpec
from bot.core.clock import Clock, SystemClock
from bot.core.decimals import ZERO, to_decimal
from bot.core.enums import Capability, OrderStatus, OrderType, Side, Timeframe
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.market import Bar, Quote
from bot.core.money import Money
from bot.core.orders import AccountSummary, Fill, OrderAck, OrderRequest, Position
from bot.core.secrets import Secret

__all__ = ["OandaAdapter"]

PRACTICE_URL, LIVE_URL = "https://api-fxpractice.oanda.com", "https://api-fxtrade.oanda.com"
_RATES = {"default": RateSpec(Decimal(20), 20)}  # the documented ceiling is 100/s
_CHAIN_LIMIT = 5
_CANDLES_PER_REQUEST = 5000


class OandaAdapter:
    name = "oanda"
    capabilities = frozenset({Capability.FX, Capability.SHORTING, Capability.PAPER})

    def __init__(
        self,
        account_id: str,
        token: Secret,
        *,
        paper: bool = True,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Clock | None = None,
        limiter: RateLimiter | None = None,
        guard_duplicates: bool = True,
        poll_seconds: float = 1.0,
    ) -> None:
        self.paper = paper
        self.account_id = account_id
        self._token = token
        self._clock: Clock = clock or SystemClock()
        self._guard = guard_duplicates
        self._poll = poll_seconds
        self._connected = False
        self._specs: dict[str, InstrumentSpec] = {}
        self._cursor: str | None = None  # last transaction id seen by the fill stream
        self._order_ref: dict[str, str | None] = {}  # broker order id -> our client id
        self._rest = RestClient(
            PRACTICE_URL if paper else LIVE_URL,
            headers=self._headers,
            limiter=limiter or RateLimiter(_RATES),
            error_mapper=_map_error,
            transport=transport,
        )
        if not paper:
            self.capabilities = self.capabilities - {Capability.PAPER}

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token.reveal()}",
            "Accept-Datetime-Format": "RFC3339",
        }

    def _path(self, tail: str) -> str:
        return f"/v3/accounts/{self.account_id}{tail}"

    def client_ref(self, client_order_id: str) -> str:
        return client_order_id

    def _require(self) -> None:
        if not self._connected:
            raise TransientError("oanda adapter is not connected")

    # ------------------------------------------------------------------ connection / health
    async def connect(self) -> None:
        body = await self._rest.request("GET", self._path("/summary"))
        self._cursor = str(body.get("lastTransactionID") or "") or None
        await self.instrument_master()
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False

    async def aclose(self) -> None:
        self._connected = False
        await self._rest.aclose()

    async def health(self) -> HealthStatus:
        now = self._clock.now()
        try:
            body = await self._rest.request("GET", self._path("/summary"))
        except AdapterError as exc:
            return HealthStatus(ok=False, detail=str(exc), checked_at=now)
        acct = body["account"]
        closeout = to_decimal(acct.get("marginCloseoutPercent") or 0)
        env = "practice" if self.paper else "LIVE"
        return HealthStatus(
            ok=self._connected and closeout < Decimal("0.5"),
            detail=f"{env} account {self.account_id}; margin closeout {closeout:.0%}",
            checked_at=now,
        )

    # ------------------------------------------------------------------ account
    async def account_summary(self) -> AccountSummary:
        self._require()
        a = (await self._rest.request("GET", self._path("/summary")))["account"]
        ccy = str(a["currency"])
        nav, balance = to_decimal(a["NAV"]), to_decimal(a["balance"])
        used, avail = to_decimal(a["marginUsed"]), to_decimal(a["marginAvailable"])
        return AccountSummary(
            account_id=self.account_id,
            broker=self.name,
            equity=Money(amount=nav, currency=ccy),
            cash=Money(amount=balance, currency=ccy),
            margin_used=Money(amount=used, currency=ccy),
            margin_available=Money(amount=max(ZERO, avail), currency=ccy),
            as_of=self._clock.now(),
        )

    async def positions(self) -> list[Position]:
        self._require()
        body = await self._rest.request("GET", self._path("/openPositions"))
        out: list[Position] = []
        for row in body.get("positions", []):
            long_u = to_decimal((row.get("long") or {}).get("units") or 0)
            short_u = to_decimal((row.get("short") or {}).get("units") or 0)
            if long_u != 0 and short_u != 0:
                raise AdapterError(
                    f"{row['instrument']} is hedged (long and short open): not supported"
                )
            net = long_u + short_u  # short units are negative
            if net == 0:
                continue
            side = row["long"] if net > 0 else row["short"]
            key = mapping.instrument_key(str(row["instrument"]))
            spec = self._specs.get(key)
            if spec is None:
                raise AdapterError(f"position in {key} is not in the instrument master")
            out.append(
                Position(
                    instrument=spec.instrument,
                    quantity=net,
                    avg_price=to_decimal(side["averagePrice"]),
                    broker=self.name,
                    account_id=self.account_id,
                    updated_at=self._clock.now(),
                )
            )
        return out

    # ------------------------------------------------------------------ orders
    def _order_body(self, req: OrderRequest) -> dict[str, Any]:
        otype = req.order_type
        if otype not in (OrderType.MARKET, OrderType.LIMIT, OrderType.STOP):
            raise NotSupportedError(f"OANDA has no {otype.value} order for this adapter")
        units = req.quantity if req.side is Side.BUY else -req.quantity
        order: dict[str, Any] = {
            "type": otype.value,
            "instrument": mapping.oanda_name(req.instrument.symbol),
            "units": mapping.qty_text(units),
            "timeInForce": mapping.tif_for(otype, req.time_in_force),
            "positionFill": "REDUCE_ONLY" if req.reduce_only else "DEFAULT",
            "clientExtensions": {"id": req.client_order_id, "tag": req.strategy_id[:32]},
        }
        if otype is OrderType.LIMIT:
            if req.limit_price is None:
                raise OrderRejectedError("limit order without a price", "LIMIT_PRICE")
            order["price"] = format(req.limit_price, "f")
        if otype is OrderType.STOP:
            if req.stop_price is None:
                raise OrderRejectedError("stop order without a stop price", "STOP_PRICE")
            order["price"] = format(req.stop_price, "f")
        if req.time_in_force.value == "GTD":
            raise NotSupportedError("GTD is not mapped for OANDA")
        return {"order": order}

    async def place_order(self, req: OrderRequest) -> OrderAck:
        self._require()
        if f"FOREX:{req.instrument.symbol}" not in self._specs:
            raise OrderRejectedError(f"{req.instrument.symbol} is not tradable here", "UNKNOWN")
        body = self._order_body(req)
        if self._guard and await self.order_status(req.client_order_id) is not None:
            raise OrderRejectedError(f"order {req.client_order_id} already exists", "DUPLICATE")
        res = await self._rest.request("POST", self._path("/orders"), json_body=body, mutating=True)
        return self._ack(req.client_order_id, res)

    def _ack(self, cid: str, res: dict[str, Any]) -> OrderAck:
        created = res.get("orderCreateTransaction") or {}
        fill = res.get("orderFillTransaction")
        cancel = res.get("orderCancelTransaction")
        broker_id = str(created.get("id") or (fill or {}).get("orderID") or "")
        if fill is not None:
            status = OrderStatus.FILLED
        elif cancel is not None:
            status = OrderStatus.CANCELLED
        else:
            status = OrderStatus.ACKNOWLEDGED
        if broker_id:
            self._order_ref[broker_id] = cid or None
        return OrderAck(
            client_order_id=cid,
            broker_order_id=broker_id or None,
            status=status,
            received_at=self._clock.now(),
            message=str((cancel or {}).get("reason") or "") or None,
        )

    async def modify_order(self, broker_order_id: str, changes: OrderChanges) -> OrderAck:
        """Replace: OANDA cancels the order and creates a **new** one (new id in the ack)."""
        self._require()
        if changes.order_type is not None or changes.time_in_force is not None:
            raise NotSupportedError("only quantity and price can be changed")
        cur = (await self._rest.request("GET", self._path(f"/orders/{broker_order_id}")))["order"]
        units = to_decimal(cur["units"])
        if changes.quantity is not None:
            units = changes.quantity if units > 0 else -changes.quantity
        new_price = changes.limit_price if changes.limit_price is not None else changes.stop_price
        order = {
            "type": cur["type"],
            "instrument": cur["instrument"],
            "units": mapping.qty_text(units),
            "price": format(new_price, "f") if new_price is not None else str(cur["price"]),
            "timeInForce": cur.get("timeInForce", "GTC"),
            "positionFill": cur.get("positionFill", "DEFAULT"),
        }
        res = await self._rest.request(
            "PUT",
            self._path(f"/orders/{broker_order_id}"),
            json_body={"order": order},
            mutating=True,
        )
        cid = self._order_ref.get(broker_order_id) or (cur.get("clientExtensions") or {}).get("id")
        ack = self._ack(str(cid or ""), res)
        if ack.broker_order_id and cid:
            self._order_ref[ack.broker_order_id] = str(cid)
        return ack

    async def cancel_order(self, broker_order_id: str) -> None:
        self._require()
        await self._rest.request(
            "PUT", self._path(f"/orders/{broker_order_id}/cancel"), mutating=True
        )

    async def _filled(self, row: dict[str, Any]) -> tuple[Decimal | None, Decimal | None]:
        """Filled units and average price from the filling transaction, if there is one."""
        tid = row.get("fillingTransactionID")
        if not tid:
            return None, None
        tx = (await self._rest.request("GET", self._path(f"/transactions/{tid}")))["transaction"]
        units = abs(to_decimal(tx["units"])) if tx.get("units") else None
        return units, to_decimal(tx["price"]) if tx.get("price") else None

    async def _to_order(self, row: dict[str, Any]) -> BrokerOrder:
        filled, avg = await self._filled(row)
        order = mapping.to_broker_order(row, filled=filled, avg_price=avg)
        ref = order.client_ref or await self._root_ref(row)
        if ref and ref != order.client_ref:
            order = order.model_copy(update={"client_order_id": ref, "client_ref": ref})
        self._order_ref[order.broker_order_id] = ref
        return order

    async def _root_ref(self, row: dict[str, Any]) -> str | None:
        """Our client id for a replacement order: walk back through ``replacesOrderID``."""
        for _ in range(_CHAIN_LIMIT):
            parent = row.get("replacesOrderID")
            if not parent:
                ext = row.get("clientExtensions") or {}
                return str(ext["id"]) if ext.get("id") else None
            try:
                row = (await self._rest.request("GET", self._path(f"/orders/{parent}")))["order"]
            except OrderRejectedError:
                return None
        return None

    async def open_orders(self) -> list[BrokerOrder]:
        self._require()
        body = await self._rest.request("GET", self._path("/pendingOrders"))
        return [await self._to_order(r) for r in body.get("orders", [])]

    async def order_status(self, client_order_id: str) -> BrokerOrder | None:
        self._require()
        try:
            body = await self._rest.request("GET", self._path(f"/orders/@{client_order_id}"))
        except OrderRejectedError as exc:
            if exc.code == "404":
                return None
            raise
        row = body["order"]
        for _ in range(_CHAIN_LIMIT):  # follow replacements so the original id keeps resolving
            child = row.get("replacedByOrderID")
            if not child:
                break
            row = (await self._rest.request("GET", self._path(f"/orders/{child}")))["order"]
        order = await self._to_order(row)
        return order.model_copy(
            update={"client_order_id": client_order_id, "client_ref": client_order_id}
        )

    # ------------------------------------------------------------------ fills
    async def _fill_from(self, tx: dict[str, Any]) -> Fill | None:
        if tx.get("type") != "ORDER_FILL" or not tx.get("units") or not tx.get("price"):
            return None
        units = to_decimal(tx["units"])
        if units == 0:
            return None
        oid = str(tx["orderID"])
        if oid not in self._order_ref:
            try:
                row = (await self._rest.request("GET", self._path(f"/orders/{oid}")))["order"]
                self._order_ref[oid] = await self._root_ref(row)
            except OrderRejectedError:
                self._order_ref[oid] = None
        commission = to_decimal(tx.get("commission") or 0)
        fees = None
        if commission:
            fees = Money(amount=abs(commission), currency=str(tx.get("accountCurrency", "USD")))
        return Fill(
            fill_id=str(tx["id"]),
            broker=self.name,
            client_order_id=self._order_ref.get(oid),
            broker_order_id=oid,
            instrument_key=mapping.instrument_key(str(tx["instrument"])),
            side=Side.BUY if units > 0 else Side.SELL,
            quantity=abs(units),
            price=to_decimal(tx["price"]),
            fees=fees,
            exchange_ts=mapping.parse_time(str(tx["time"])),
            receive_ts=self._clock.now(),
        )

    async def executions_after(self, transaction_id: str) -> list[Fill]:
        """Fills after a transaction id (``transactions/sinceid``); advances the stream cursor."""
        self._require()
        body = await self._rest.request(
            "GET", self._path("/transactions/sinceid"), params={"id": transaction_id}
        )
        fills = [f for f in [await self._fill_from(t) for t in body.get("transactions", [])] if f]
        self._cursor = str(body.get("lastTransactionID") or transaction_id)
        return fills

    async def executions_since(self, since: datetime) -> list[Fill]:
        """Fills after ``since`` (time-range list, then each page)."""
        self._require()
        body = await self._rest.request(
            "GET",
            self._path("/transactions"),
            params={
                "from": since.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                "to": self._clock.now().astimezone(UTC).isoformat().replace("+00:00", "Z"),
                "type": "ORDER_FILL",
            },
        )
        fills: list[Fill] = []
        for page in body.get("pages", []):
            data = await self._rest.request("GET", httpx.URL(str(page)).raw_path.decode())
            fills += [
                f for f in [await self._fill_from(t) for t in data.get("transactions", [])] if f
            ]
        return fills

    async def stream_fills(self) -> AsyncIterator[Fill]:
        """Polls ``transactions/sinceid``.  Raises (``TransientError``) on failure: the OMS owns
        reconnecting; ``executions_after(cursor)`` recovers anything missed."""
        self._require()
        while self._connected:
            if self._cursor is None:
                summary = await self._rest.request("GET", self._path("/summary"))
                self._cursor = str(summary["lastTransactionID"])
            for fill in await self.executions_after(self._cursor):
                yield fill
            await asyncio.sleep(self._poll)

    # ------------------------------------------------------------------ market data
    async def stream_quotes(self, instruments: list[Instrument]) -> AsyncIterator[Quote]:
        self._require()
        names = ",".join(mapping.oanda_name(i.symbol) for i in instruments)
        while self._connected:
            body = await self._rest.request(
                "GET", self._path("/pricing"), params={"instruments": names}
            )
            now = self._clock.now()
            for p in body.get("prices", []):
                if not p.get("tradeable", True) or not p.get("bids") or not p.get("asks"):
                    continue
                bid, ask = to_decimal(p["bids"][0]["price"]), to_decimal(p["asks"][0]["price"])
                yield Quote(
                    instrument_key=mapping.instrument_key(str(p["instrument"])),
                    bid=bid,
                    ask=ask,
                    last=(bid + ask) / 2,
                    exchange_ts=mapping.parse_time(str(p["time"])),
                    receive_ts=now,
                )
            await asyncio.sleep(self._poll)

    async def history(
        self, inst: Instrument, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        self._require()
        gran = mapping.GRANULARITY.get(tf)
        if gran is None:
            raise NotSupportedError(f"timeframe {tf.value} is not available")
        bars: dict[datetime, Bar] = {}
        now = self._clock.now()
        cursor = start
        while cursor < end:
            body = await self._rest.request(
                "GET",
                f"/v3/instruments/{mapping.oanda_name(inst.symbol)}/candles",
                params={
                    "price": "M",
                    "granularity": gran,
                    "from": cursor.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                    "count": str(_CANDLES_PER_REQUEST),
                },
            )
            candles = body.get("candles", [])
            if not candles:
                break
            for c in candles:
                opened = mapping.parse_time(str(c["time"]))
                if opened >= end or not c.get("complete") or opened + tf.duration > now:
                    continue
                mid = c["mid"]
                bars[opened] = Bar(
                    instrument_key=inst.key,
                    timeframe=tf,
                    open=to_decimal(mid["o"]),
                    high=to_decimal(mid["h"]),
                    low=to_decimal(mid["l"]),
                    close=to_decimal(mid["c"]),
                    volume=to_decimal(c.get("volume") or 0),
                    exchange_ts=opened,
                    receive_ts=now,
                )
            last = mapping.parse_time(str(candles[-1]["time"]))
            if last <= cursor and len(candles) < _CANDLES_PER_REQUEST:
                break
            cursor = last + timedelta(microseconds=1)
            if len(candles) < _CANDLES_PER_REQUEST:
                break
        return [bars[k] for k in sorted(bars)]

    async def instrument_master(self) -> list[InstrumentSpec]:
        body = await self._rest.request("GET", self._path("/instruments"))
        today = self._clock.now().date()
        specs = [
            s
            for s in (mapping.spec_from_instrument(r, today) for r in body.get("instruments", []))
            if s is not None
        ]
        self._specs = {s.key: s for s in specs}
        return specs


def _map_error(status: int, body: Any, text: str) -> AdapterError | None:
    """OANDA errors: ``{"errorMessage": ...}``; rejects add ``rejectReason``."""
    message = text[:200]
    code = str(status)
    if isinstance(body, dict):
        message = str(body.get("errorMessage") or message)
        reject = body.get("orderRejectTransaction") or {}
        cancel = body.get("orderCancelTransaction") or {}
        reason = reject.get("rejectReason") or cancel.get("reason") or body.get("errorCode")
        if reason and status != 404:
            code = str(reason)
            message = f"{message} ({reason})" if message else str(reason)
    if status in (401, 403):
        return AuthError(f"OANDA rejected the credentials: {message}")
    if status in (400, 404, 405):
        return OrderRejectedError(message, code if status != 404 else "404")
    return None
