"""ICICI Direct Breeze adapter (India: NSE cash, NSE F&O).

Docs read 2026-10-02 (api.icicidirect.com/breezeapi/documents).  Confirmed there: base
``https://api.icicidirect.com/breezeapi/api/v1/``; headers ``X-Checksum`` (SHA256 of timestamp + JSON payload + secret key),
``X-Timestamp`` (ISO-8601 UTC, 0 ms), ``X-AppKey``, ``X-SessionToken`` (from CustomerDetails after the customer logs in);
**GET requests carry a JSON body**; ``POST /order`` with ``stock_code``, ``exchange_code`` (NSE/NFO), ``product``
(cash/futures/options/btst), ``action`` (buy/sell), ``order_type`` (**limit/stoploss only: market orders are prohibited**),
``quantity``, ``price``, ``validity`` (day/ioc), derivatives add ``expiry_date``/``right``/``strike_price``, optional
``user_remark`` (**no spaces or special characters**) and ``stoploss``; ``GET /order`` by id, or a list by exchange and date range
(**max 10 days**); ``DELETE /order``, ``PUT /order``; order statuses Requested, Queued, Ordered, Partially Executed, Executed,
Rejected, Expired, Partially Executed And Expired, Partially Executed And Cancelled, Freezed, Cancelled; response fields for
orders, positions, funds and quotes; limits **100 calls/minute, 5,000/day**, 10 order actions/second; orders only from a
registered static IP; the session-token lifetime is not stated.

Design consequences: no market orders; fills are *derived* from each order's executed quantity (the trade-list shape is not
documented); quotes are one call per instrument; a daily call budget protects the 5,000/day cap (reads are refused near it,
order actions keep a reserve); an error answer to a mutating call is treated as AMBIGUOUS (the order may exist) because the
body does not distinguish validation from system errors.  UNVERIFIED items are listed in docs/brokers/breeze.md.
"""

from __future__ import annotations

import csv
import hashlib
import io
import zipfile
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import httpx

from bot.brokers.base import (
    AdapterError,
    AmbiguousError,
    AuthError,
    BrokerOrder,
    HealthStatus,
    NotSupportedError,
    OrderChanges,
    OrderRejectedError,
    RateLimitError,
    TransientError,
)
from bot.brokers.http import RestClient
from bot.brokers.india import IST, make_spec, next_daily_expiry, parse_broker_time
from bot.brokers.ratelimit import RateLimiter, RateSpec
from bot.brokers.restbase import RestBrokerAdapter
from bot.core.clock import Clock
from bot.core.decimals import ZERO, to_decimal
from bot.core.enums import (
    AssetClass,
    Capability,
    OrderStatus,
    OrderType,
    ProductType,
    Side,
    Timeframe,
    TimeInForce,
)
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.market import Bar, Quote
from bot.core.money import Money
from bot.core.orders import AccountSummary, Fill, OrderAck, OrderRequest, Position
from bot.core.secrets import Secret

__all__ = ["BreezeAdapter"]

API_URL = "https://api.icicidirect.com"
_P = "/breezeapi/api/v1"
MASTER_URL = "https://directlink.icicidirect.com/NewSecurityMaster/SecurityMaster.zip"
DAILY_CALL_CAP = 5000
ORDER_RESERVE = 300  # calls kept back for order actions and status queries
_TYPE = {OrderType.LIMIT: "limit", OrderType.STOP_LIMIT: "stoploss"}
_TYPE_BACK = {"limit": OrderType.LIMIT, "stoploss": OrderType.STOP_LIMIT}
_SEGMENT = {
    AssetClass.EQUITY: "cash",
    AssetClass.FUTURE: "futures",
    AssetClass.OPTION: "options",
}
_AUTH_WORDS = ("session", "token", "unauthor", "checksum", "appkey")
_CANCELLED = {
    "cancelled",
    "expired",
    "partially executed and expired",
    "partially executed and cancelled",
}


def status_for(raw: str, filled: Decimal) -> OrderStatus:  # noqa: PLR0911
    s = raw.strip().lower()
    if s == "executed":
        return OrderStatus.FILLED
    if s == "partially executed":
        return OrderStatus.PARTIALLY_FILLED
    if s in _CANCELLED:
        return OrderStatus.CANCELLED
    if s == "rejected":
        return OrderStatus.REJECTED
    if s == "requested":
        return OrderStatus.SUBMITTING
    if s in ("queued", "ordered"):
        return OrderStatus.PARTIALLY_FILLED if filled > 0 else OrderStatus.ACKNOWLEDGED
    return OrderStatus.UNKNOWN  # "Freezed" and anything new: ask, never guess


def _norm(value: Any) -> str:
    """A comparable text for strike/expiry/right so orders, positions and the master agree."""
    return str(value or "").strip().lower()


def instrument_key(  # noqa: PLR0917
    exchange: Any, stock: Any, product: Any, expiry: Any, right: Any, strike: Any
) -> str:
    exp = _norm(expiry)[:10]
    rt = _norm(right)
    rt = "" if rt in ("others", "other", "-") else rt
    try:
        st = (
            format(Decimal(str(strike)).normalize(), "f")
            if strike not in (None, "", "0", 0)
            else ""
        )
    except ArithmeticError:
        st = ""
    st = "" if st in ("0", "") else st
    return "|".join((_norm(exchange), _norm(stock), _norm(product), exp, rt, st))


class BreezeAdapter(RestBrokerAdapter):
    name = "breeze"
    capabilities = frozenset(
        {
            Capability.EQUITY,
            Capability.ETF,
            Capability.FUTURES,
            Capability.OPTIONS,
            Capability.SHORTING,
        }
    )
    paper = False
    max_ref_length = 20  # UNVERIFIED; remarks must be alphanumeric

    def __init__(
        self,
        app_key: str,
        secret_key: Secret,
        session_token: Secret,
        *,
        client_code: str = "breeze",
        token_issued_at: datetime,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Clock | None = None,
        limiter: RateLimiter | None = None,
        poll_seconds: float = 10.0,
        guard_duplicates: bool = True,
        master_url: str = MASTER_URL,
        exchanges: Sequence[str] = ("NSE", "NFO"),
    ) -> None:
        super().__init__(clock=clock, poll_seconds=poll_seconds, guard_duplicates=guard_duplicates)
        self._app_key, self._secret, self._session = app_key, secret_key, session_token
        self.client_code, self.token_issued_at = client_code, token_issued_at
        self._master_url, self._exchanges = master_url, tuple(exchanges)
        self._index: dict[str, InstrumentSpec] = {}
        self._exchange_of: dict[str, str] = {}
        self._reported: dict[str, tuple[Decimal, Decimal]] = {}  # order id -> (qty, qty * avg)
        self._calls_day: tuple[date, int] = (self._today(), 0)
        shared = limiter or RateLimiter(
            {"default": RateSpec(Decimal("1.5"), 5), "orders": RateSpec(Decimal("8"), 8)}
        )

        def headers() -> dict[str, str]:
            return {
                "X-AppKey": app_key,
                "X-SessionToken": session_token.reveal(),
                "Accept": "application/json",
            }

        self._rest = RestClient(
            API_URL, headers=headers, limiter=shared, signer=self._sign, transport=transport
        )
        self._http = httpx.AsyncClient(transport=transport, timeout=120)

    # ------------------------------------------------------------------ signing / session
    def _stamp(self) -> str:
        return self._clock.now().astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    def _sign(self, method: str, path: str, body: str) -> dict[str, str]:
        stamp = self._stamp()
        digest = hashlib.sha256((stamp + body + self._secret.reveal()).encode()).hexdigest()
        return {"X-Timestamp": stamp, "X-Checksum": f"token {digest}"}

    def _today(self) -> date:
        return self._clock.now().astimezone(IST).date()

    @property
    def session_expires_at(self) -> datetime:
        return next_daily_expiry(self.token_issued_at, time(6, 0))  # lifetime not documented

    async def aclose(self) -> None:
        self._connected = False
        await self._rest.aclose()
        await self._http.aclose()

    def _budget(self, *, mutating: bool) -> None:
        day, n = self._calls_day
        if day != self._today():
            day, n = self._today(), 0
        limit = DAILY_CALL_CAP if mutating else DAILY_CALL_CAP - ORDER_RESERVE
        if n >= limit:
            raise RateLimitError(
                f"Breeze daily call budget used ({n}/{DAILY_CALL_CAP}); reads stop {ORDER_RESERVE} calls early",
                timedelta(hours=1),
            )
        self._calls_day = (day, n + 1)

    @property
    def calls_today(self) -> int:
        return self._calls_day[1] if self._calls_day[0] == self._today() else 0

    async def _call(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        endpoint: str = "default",
        mutating: bool = False,
        critical: bool = False,
    ) -> Any:
        self._budget(
            mutating=mutating or critical
        )  # critical reads (order book) may use the reserve
        res = await self._rest.request(
            method, f"{_P}{path}", json_body=body or {}, endpoint=endpoint, mutating=mutating
        )
        if not isinstance(res, dict):
            cls = AmbiguousError if mutating else TransientError
            raise cls("Breeze returned a non-JSON answer")
        error = res.get("Error")
        if res.get("Status") == 200 and not error:
            return res.get("Success")
        message = str(error or f"status {res.get('Status')}")
        low = message.lower()
        if any(w in low for w in _AUTH_WORDS):
            raise AuthError(f"Breeze rejected the session: {message}")
        if "limit" in low and ("api" in low or "call" in low or "minute" in low):
            raise RateLimitError(message, timedelta(seconds=30))
        if mutating:
            raise AmbiguousError(f"Breeze answered '{message}': the order may exist")
        raise TransientError(f"Breeze: {message}")

    # ------------------------------------------------------------------ session hooks
    async def _login(self) -> None:
        if self._clock.now() >= self.session_expires_at:
            raise AuthError("the Breeze session token has expired: log in again")
        await self._call("GET", "/funds")

    async def _ping(self) -> HealthStatus:
        await self._call("GET", "/funds")
        return HealthStatus(
            ok=True,
            detail=f"Breeze session valid ({self.calls_today}/{DAILY_CALL_CAP} calls today)",
            checked_at=self._clock.now(),
            session_expires_at=self.session_expires_at,
        )

    async def _account(self) -> AccountSummary:
        d = await self._call("GET", "/funds")
        total = to_decimal(d["total_bank_balance"])
        blocked = to_decimal(d.get("block_by_trade_balance") or 0)
        allocated = to_decimal(d.get("allocated_equity") or 0) - to_decimal(
            d.get("block_by_trade_equity") or 0
        )
        return AccountSummary(
            account_id=self.client_code,
            broker=self.name,
            equity=Money(amount=total, currency="INR"),
            cash=Money(amount=max(ZERO, total - blocked), currency="INR"),
            margin_used=Money(amount=blocked, currency="INR"),
            margin_available=Money(amount=max(ZERO, allocated), currency="INR"),
            as_of=self._clock.now(),
        )

    def _spec_for(self, row: dict[str, Any]) -> InstrumentSpec | None:
        key = instrument_key(
            row.get("exchange_code"),
            row.get("stock_code"),
            row.get("product_type"),
            row.get("expiry_date"),
            row.get("right"),
            row.get("strike_price"),
        )
        return self._index.get(key)

    async def _positions(self) -> list[Position]:
        out: list[Position] = []
        for r in (await self._call("GET", "/portfoliopositions")) or []:
            qty = to_decimal(r["quantity"])
            if qty == 0:
                continue
            spec = self._spec_for(r)
            if spec is None:
                raise AdapterError(
                    f"position in {r.get('stock_code')} is not in the security master; refresh it"
                )
            signed = -qty if _norm(r.get("action")) == "sell" else qty
            out.append(
                Position(
                    instrument=spec.instrument,
                    quantity=signed,
                    avg_price=to_decimal(r.get("average_price") or 0),
                    mark_price=to_decimal(r["ltp"]) if r.get("ltp") else None,
                    product=ProductType.CNC
                    if spec.instrument.asset_class is AssetClass.EQUITY
                    else ProductType.NRML,
                    broker=self.name,
                    account_id=self.client_code,
                    updated_at=self._clock.now(),
                )
            )
        return out

    # ------------------------------------------------------------------ orders
    def _to_order(self, r: dict[str, Any]) -> BrokerOrder:
        qty = to_decimal(r["quantity"])
        pending = to_decimal(r.get("pending_quantity") or 0)
        cancelled = to_decimal(r.get("cancelled_quantity") or 0)
        filled = max(ZERO, qty - pending - cancelled)
        spec = self._spec_for(r)
        tag = str(r["user_remark"]) if r.get("user_remark") else None
        otype = _TYPE_BACK.get(_norm(r.get("order_type")), OrderType.LIMIT)
        raw = str(r.get("status") or "")
        price = to_decimal(r["price"]) if r.get("price") not in (None, "", "0", 0) else None
        stop = to_decimal(r["stoploss"]) if r.get("stoploss") not in (None, "", "0", 0) else None
        return BrokerOrder(
            client_order_id=tag,
            client_ref=tag,
            broker_order_id=str(r["order_id"]),
            status=status_for(raw, filled),
            instrument_key=spec.key if spec else f"UNKNOWN:{r.get('stock_code')}",
            side=Side.BUY if _norm(r.get("action")) == "buy" else Side.SELL,
            order_type=otype,
            quantity=qty,
            filled_quantity=min(filled, qty),
            avg_fill_price=to_decimal(r["average_price"])
            if filled > 0 and r.get("average_price")
            else None,
            limit_price=price if otype is OrderType.LIMIT or price else None,
            stop_price=stop,
            time_in_force=TimeInForce.IOC if _norm(r.get("validity")) == "ioc" else TimeInForce.DAY,
            reject_reason=None,
            updated_at=parse_broker_time(r["order_datetime"], self._clock.now())
            if r.get("order_datetime")
            else self._clock.now(),
            raw_status=raw,
        )

    async def _book(self) -> list[dict[str, Any]]:
        start = self._clock.now().astimezone(IST).replace(hour=0, minute=0, second=0, microsecond=0)
        rows: list[dict[str, Any]] = []
        for exch in self._exchanges:
            body = {
                "exchange_code": exch,
                "from_date": start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "to_date": (start + timedelta(days=1))
                .astimezone(UTC)
                .strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            }
            for row in (await self._call("GET", "/order", body, critical=True)) or []:
                self._exchange_of[str(row["order_id"])] = exch
                rows.append(row)
        return rows

    async def _open_orders(self) -> list[BrokerOrder]:
        live = {OrderStatus.SUBMITTING, OrderStatus.ACKNOWLEDGED, OrderStatus.PARTIALLY_FILLED}
        return [o for o in (self._to_order(r) for r in await self._book()) if o.status in live]

    async def _order_by_ref(self, ref: str) -> BrokerOrder | None:
        for r in await self._book():
            if str(r.get("user_remark") or "") == ref:
                return self._to_order(r)
        return None

    def _product_for(self, spec: InstrumentSpec, req: OrderRequest) -> str:
        segment = _SEGMENT.get(spec.instrument.asset_class)
        if segment is None:
            raise OrderRejectedError("asset class not mapped for Breeze", "UNSUPPORTED")
        wanted = ProductType.CNC if segment == "cash" else ProductType.NRML
        if req.product is not wanted:
            raise OrderRejectedError(
                f"Breeze product mapping here is cash=CNC and futures/options=NRML, not {req.product.value}",
                "UNSUPPORTED",
            )
        return segment

    def _validate(self, req: OrderRequest) -> None:
        if req.order_type is OrderType.MARKET:
            raise OrderRejectedError(
                "Breeze prohibits market orders (SEBI); use a marketable limit", "MARKET_PROHIBITED"
            )
        if req.order_type not in _TYPE or req.time_in_force not in (
            TimeInForce.DAY,
            TimeInForce.IOC,
        ):
            raise OrderRejectedError(
                "order shape not mapped for Breeze (limit/stop-limit, DAY/IOC)", "UNSUPPORTED"
            )
        spec = self._specs.get(req.instrument.key)
        if spec is None:
            raise OrderRejectedError(
                f"{req.instrument.key} is not in the security master", "UNKNOWN"
            )
        self._product_for(spec, req)

    @staticmethod
    def _parts(spec: InstrumentSpec) -> dict[str, str]:
        exch, stock, product, expiry, right, strike = spec.tokens["breeze"].split("|")
        return {
            "exchange_code": exch.upper(),
            "stock_code": stock.upper(),
            "product": product,
            "expiry": expiry,
            "right": right,
            "strike": strike,
        }

    async def _place(self, req: OrderRequest, ref: str) -> OrderAck:
        spec = self._specs[req.instrument.key]
        parts = self._parts(spec)
        body: dict[str, Any] = {
            "stock_code": parts["stock_code"],
            "exchange_code": parts["exchange_code"],
            "product": self._product_for(spec, req),
            "action": req.side.value.lower(),
            "order_type": _TYPE[req.order_type],
            "stoploss": format(req.stop_price, "f") if req.stop_price is not None else "",
            "quantity": str(int(req.quantity)),
            "price": format(req.limit_price, "f") if req.limit_price is not None else "0",
            "validity": "ioc" if req.time_in_force is TimeInForce.IOC else "day",
            "validity_date": self._clock.now().astimezone(UTC).strftime("%Y-%m-%dT06:00:00.000Z"),
            "disclosed_quantity": "0",
            "user_remark": ref,
        }
        if parts["expiry"]:
            body["expiry_date"] = f"{parts['expiry']}T06:00:00.000Z"
            body["right"] = parts["right"] or "others"
            body["strike_price"] = parts["strike"] or "0"
        res = await self._call("POST", "/order", body, endpoint="orders", mutating=True)
        if not isinstance(res, dict) or not res.get("order_id"):
            raise AmbiguousError(
                "Breeze answered the order without an order_id: the order may exist"
            )
        self._exchange_of[str(res["order_id"])] = parts["exchange_code"]
        return OrderAck(
            client_order_id=req.client_order_id,
            broker_order_id=str(res["order_id"]),
            status=OrderStatus.ACKNOWLEDGED,
            received_at=self._clock.now(),
        )

    async def _exchange_for(self, order_id: str) -> str:
        if order_id not in self._exchange_of:
            await self._book()
        if order_id not in self._exchange_of:
            raise OrderRejectedError("order not found", "404")
        return self._exchange_of[order_id]

    async def _modify(self, broker_order_id: str, changes: OrderChanges) -> OrderAck:
        exch = await self._exchange_for(broker_order_id)
        current = next(
            (r for r in await self._book() if str(r["order_id"]) == broker_order_id), None
        )
        if current is None:
            raise OrderRejectedError("order not found", "404")
        body = {
            "order_id": broker_order_id,
            "exchange_code": exch,
            "order_type": current["order_type"],
            "stoploss": format(changes.stop_price, "f")
            if changes.stop_price is not None
            else str(current.get("stoploss") or ""),
            "quantity": str(int(changes.quantity))
            if changes.quantity is not None
            else str(current["quantity"]),
            "price": format(changes.limit_price, "f")
            if changes.limit_price is not None
            else str(current.get("price") or "0"),
            "validity": current.get("validity", "day"),
            "disclosed_quantity": "0",
            "validity_date": self._clock.now().astimezone(UTC).strftime("%Y-%m-%dT06:00:00.000Z"),
        }
        await self._call("PUT", "/order", body, endpoint="orders", mutating=True)
        return OrderAck(
            client_order_id="",
            broker_order_id=broker_order_id,
            status=OrderStatus.ACKNOWLEDGED,
            received_at=self._clock.now(),
        )

    async def _cancel(self, broker_order_id: str) -> None:
        exch = await self._exchange_for(broker_order_id)
        await self._call(
            "DELETE",
            "/order",
            {"order_id": broker_order_id, "exchange_code": exch},
            endpoint="orders",
            mutating=True,
        )

    async def _fills(self, since: datetime) -> list[Fill]:
        """Derived from the cumulative executed quantity (the trade-list shape is undocumented)."""
        out: list[Fill] = []
        for r in await self._book():
            order = self._to_order(r)
            oid = str(r["order_id"])
            prior_qty, prior_cost = self._reported.get(oid, (ZERO, ZERO))
            if order.filled_quantity <= prior_qty or order.avg_fill_price is None:
                continue
            spec = self._spec_for(r)
            if spec is None:
                continue
            delta = order.filled_quantity - prior_qty
            cost = order.filled_quantity * order.avg_fill_price
            price = (cost - prior_cost) / delta
            out.append(
                Fill(
                    fill_id=f"{oid}-{prior_qty}-{order.filled_quantity}",
                    broker=self.name,
                    client_order_id=order.client_ref,
                    broker_order_id=oid,
                    instrument_key=spec.key,
                    side=order.side,
                    quantity=delta,
                    price=price,
                    exchange_ts=order.updated_at,
                    receive_ts=self._clock.now(),
                )
            )
        for f in out:
            assert f.broker_order_id is not None
            prior_qty, prior_cost = self._reported.get(f.broker_order_id, (ZERO, ZERO))
            self._reported[f.broker_order_id] = (
                prior_qty + f.quantity,
                prior_cost + f.quantity * f.price,
            )
        return out

    # ------------------------------------------------------------------ data
    async def _quotes(self, instruments: Sequence[Instrument]) -> list[Quote]:
        out: list[Quote] = []
        now = self._clock.now()
        for (
            inst
        ) in instruments:  # one call per instrument (documented); each counts against the daily cap
            spec = self._specs.get(inst.key)
            if spec is None:
                continue
            p = self._parts(spec)
            body: dict[str, Any] = {
                "stock_code": p["stock_code"],
                "exchange_code": p["exchange_code"],
                "product_type": p["product"],
                "expiry_date": f"{p['expiry']}T06:00:00.000Z" if p["expiry"] else "",
                "right": p["right"] or "others",
                "strike_price": p["strike"] or "0",
            }
            rows = await self._call("GET", "/quotes", body)
            row = (rows or [{}])[0] if isinstance(rows, list) else rows
            if not row:
                continue
            out.append(
                Quote(
                    instrument_key=spec.key,
                    bid=to_decimal(row["best_bid_price"]) if row.get("best_bid_price") else None,
                    ask=to_decimal(row["best_offer_price"])
                    if row.get("best_offer_price")
                    else None,
                    last=to_decimal(row["ltp"]) if row.get("ltp") is not None else None,
                    bid_size=to_decimal(row["best_bid_quantity"])
                    if row.get("best_bid_quantity") is not None
                    else None,
                    ask_size=to_decimal(row["best_offer_quantity"])
                    if row.get("best_offer_quantity") is not None
                    else None,
                    exchange_ts=now,
                    receive_ts=now,
                )
            )
        return out

    # ------------------------------------------------------------------ history
    async def _bars(
        self, inst: Instrument, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        """``GET /historicalcharts`` (docs read 2026-10-03): interval 1minute/5minute/30minute/1day,
        ISO-8601 ``from_date``/``to_date``; rows carry ``datetime`` as exchange-local time
        (``2025-02-03 09:21:00``, read as IST and as the bar's *start*: UNVERIFIED, a late reading
        only delays a bar) and string prices.  The page limit is not documented, so the range is
        requested in chunks; every call counts against the 5,000/day budget."""
        interval = _HISTORY_INTERVAL.get(tf)
        if interval is None:
            raise NotSupportedError(f"Breeze has no {tf.value} candles")
        spec = self._specs.get(inst.key)
        if spec is None:
            raise NotSupportedError(f"{inst.key} is not in the Breeze instrument master")
        p = self._parts(spec)
        out: dict[datetime, Bar] = {}
        step = _HISTORY_CHUNK[tf]
        cursor = start
        while cursor < end:
            upto = min(end, cursor + step)
            body: dict[str, Any] = {
                "interval": interval,
                "from_date": cursor.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "to_date": upto.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "stock_code": p["stock_code"],
                "exchange_code": p["exchange_code"],
                "product_type": p["product"],
            }
            if p["expiry"]:
                body.update(
                    expiry_date=f"{p['expiry']}T06:00:00.000Z",
                    right=p["right"] or "others",
                    strike_price=p["strike"] or "0",
                )
            rows = await self._call("GET", "/historicalcharts", body)
            for row in rows or []:
                bar = _history_bar(row, inst.key, tf)
                if bar is not None:
                    out[bar.exchange_ts] = bar
            cursor = upto
        return [out[t] for t in sorted(out)]

    async def _master(self) -> list[InstrumentSpec]:
        try:
            response = await self._http.get(self._master_url)
        except httpx.TransportError as exc:
            raise TransientError(f"security master: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise TransientError(f"security master: HTTP {response.status_code}")
        today, specs = self._clock.now().date(), []
        try:
            archive = zipfile.ZipFile(io.BytesIO(response.content))
        except zipfile.BadZipFile as exc:
            raise TransientError("security master is not a zip file") from exc
        for member in archive.namelist():
            upper = member.upper()
            kind = (
                "FO"
                if upper.startswith("FONSE")
                else "CM"
                if upper.startswith("NSESCRIP")
                else None
            )
            if kind is None:
                continue
            rows = _read_table(archive.read(member).decode("utf-8", "replace"))
            for row in rows:
                spec = self._spec_from_row(row, kind, today)
                if spec is not None:
                    specs.append(spec)
        self._index = {s.tokens["breeze"]: s for s in specs}
        return specs

    def _spec_from_row(self, r: dict[str, str], kind: str, today: date) -> InstrumentSpec | None:  # noqa: PLR0911
        """Columns (UNVERIFIED): CM: ShortName (ICICI code), ExchangeCode (NSE symbol), Series, Lotsize, TickSize;
        FO: ShortName, InstrumentName (FUTIDX/FUTSTK/OPTIDX/OPTSTK), ExpiryDate, StrikePrice, OptionType (CE/PE), LotSize, TickSize."""
        stock = r.get("shortname", "").strip()
        if not stock:
            return None
        lot, tick = r.get("lotsize", "") or "1", r.get("ticksize", "")
        if kind == "CM":
            if r.get("series", "EQ").strip().upper() != "EQ":
                return None
            nse_symbol = r.get("exchangecode", "").strip() or stock
            native = instrument_key("NSE", stock, "cash", "", "", "")
            return make_spec(
                broker=self.name,
                exchange="NSE",
                itype="EQ",
                symbol=nse_symbol,
                as_of=today,
                native_key="breeze",
                native_id=native,
                name=r.get("companyname") or None,
                lot=lot,
                tick=tick or None,
            )
        instrument = r.get("instrumentname", "").strip().upper()
        try:
            expiry = (
                datetime.strptime(r["expirydate"].strip(), "%d-%b-%Y").replace(tzinfo=UTC).date()
            )
        except (KeyError, ValueError):
            return None
        if instrument.startswith("FUT"):
            itype, product, right, strike = "FUT", "futures", "", ""
            symbol = f"{stock}{expiry:%d%b%y}".upper() + "FUT"
        elif instrument.startswith("OPT"):
            opt = r.get("optiontype", "").strip().upper()
            if opt not in ("CE", "PE"):
                return None
            itype, product, right = opt, "options", "call" if opt == "CE" else "put"
            strike = r.get("strikeprice", "").strip()
            symbol = f"{stock}{expiry:%d%b%y}{Decimal(strike).normalize():f}{opt}".upper()
        else:
            return None
        return make_spec(
            broker=self.name,
            exchange="NFO",
            itype=itype,
            symbol=symbol,
            as_of=today,
            native_key="breeze",
            native_id=instrument_key("NFO", stock, product, expiry.isoformat(), right, strike),
            name=None,
            underlying=stock,
            lot=lot,
            tick=tick or None,
            expiry=expiry,
            strike=strike or None,
        )


def _read_table(text: str) -> list[dict[str, str]]:
    """Header names lower-cased, quotes and spaces stripped (the files are comma-separated with quoted headers)."""
    reader = csv.reader(io.StringIO(text))
    try:
        header = [h.strip().strip('"').replace(" ", "").lower() for h in next(reader)]
    except StopIteration:
        return []
    return [
        dict(zip(header, (c.strip().strip('"') for c in row), strict=False))
        for row in reader
        if row
    ]


_HISTORY_INTERVAL = {
    Timeframe.M1: "1minute",
    Timeframe.M5: "5minute",
    Timeframe.M30: "30minute",
    Timeframe.D1: "1day",
}
_HISTORY_CHUNK = {
    Timeframe.M1: timedelta(days=2),
    Timeframe.M5: timedelta(days=10),
    Timeframe.M30: timedelta(days=60),
    Timeframe.D1: timedelta(days=1000),
}


def _history_bar(row: dict[str, Any], key: str, tf: Timeframe) -> Bar | None:
    raw = str(row.get("datetime") or "").strip()
    if not raw or row.get("open") in (None, ""):
        return None
    ts = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST).astimezone(UTC)
    return Bar(
        instrument_key=key,
        timeframe=tf,
        open=to_decimal(row["open"]),
        high=to_decimal(row["high"]),
        low=to_decimal(row["low"]),
        close=to_decimal(row["close"]),
        volume=to_decimal(row.get("volume") or 0),
        exchange_ts=ts,
        receive_ts=ts + tf.duration,
    )
