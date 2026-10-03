"""DhanHQ v2 adapter (India: NSE/BSE cash, NSE F&O).

Docs read 2026-10-02 (dhanhq.co/docs/v2: orders, annexure, portfolio, funds, instruments, market-quote, historical-data).
Confirmed there: base ``https://api.dhan.co/v2``; headers ``access-token`` (JWT) and ``client-id``; ``POST /orders`` with
``dhanClientId``, ``correlationId`` (**max 30 characters**), ``transactionType``, ``exchangeSegment``, ``productType``
(CNC/INTRADAY/MARGIN/MTF/CO/BO), ``orderType`` (LIMIT/MARKET/STOP_LOSS/STOP_LOSS_MARKET), ``validity`` (DAY/IOC),
``securityId``, ``quantity``, ``price``, ``triggerPrice``; response ``orderId`` + ``orderStatus``; ``PUT/DELETE /orders/{id}``;
``GET /orders``, ``/orders/{id}``, **``/orders/external/{correlation-id}``**, ``/trades``; statuses TRANSIT, PENDING, CLOSED,
TRIGGERED, REJECTED, CANCELLED, PART_TRADED, TRADED (EXPIRED appears in the orders page); error codes ``DH-901``..``DH-910``
(901 auth, 904 rate limit, 905/906 bad input/order); ``GET /positions`` (``securityId``, ``exchangeSegment``, ``netQty``,
``buyAvg``, ``costPrice``, ``productType``); ``GET /fundlimit`` (``availabelBalance`` [sic], ``sodLimit``, ``utilizedAmount``);
instrument CSVs at ``images.dhan.co/api-data``; quotes ``POST /marketfeed/quote`` (1 request/second); history
``POST /charts/historical`` and ``/charts/intraday`` (1/5/15/25/60-minute); order placement needs a **whitelisted static IP**.

UNVERIFIED: order-book/trade-book field names, the modify body, the instrument CSV's security-id column, the error body keys,
the epoch base of history timestamps and what ``availabelBalance`` includes.  See docs/brokers/dhan.md.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import httpx

from bot.brokers.base import (
    AdapterError,
    AmbiguousError,
    AuthError,
    BrokerOrder,
    HealthStatus,
    OrderChanges,
    OrderRejectedError,
    RateLimitError,
    TransientError,
)
from bot.brokers.http import RestClient
from bot.brokers.india import jwt_expiry, make_spec, next_daily_expiry, parse_ist
from bot.brokers.ratelimit import RateLimiter, RateSpec
from bot.brokers.restbase import RestBrokerAdapter
from bot.brokers.wire import wire_number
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

__all__ = ["DhanAdapter"]

API_URL = "https://api.dhan.co"
MASTER_URL = "https://images.dhan.co/api-data/api-scrip-master.csv"
_P = "/v2"
_TYPE = {
    OrderType.LIMIT: "LIMIT",
    OrderType.MARKET: "MARKET",
    OrderType.STOP: "STOP_LOSS_MARKET",
    OrderType.STOP_LIMIT: "STOP_LOSS",
}
_TYPE_BACK = {v: k for k, v in _TYPE.items()}
_PRODUCT = {ProductType.CNC: "CNC", ProductType.MIS: "INTRADAY", ProductType.NRML: "MARGIN"}
_PRODUCT_BACK = {v: k for k, v in _PRODUCT.items()}
_INTERVALS = {Timeframe.M1: 1, Timeframe.M5: 5, Timeframe.M15: 15, Timeframe.H1: 60}
_SEGMENT = {("NSE", "E"): "NSE_EQ", ("NSE", "D"): "NSE_FNO", ("BSE", "E"): "BSE_EQ"}
_INSTRUMENT_TYPE = {
    "EQUITY": "EQ",
    "FUTIDX": "FUT",
    "FUTSTK": "FUT",
    "OPTIDX": "OPT",
    "OPTSTK": "OPT",
}
_WORKING = {"PENDING", "TRIGGERED"}


def status_for(raw: str, filled: Decimal) -> OrderStatus:  # noqa: PLR0911
    s = raw.strip().upper()
    if s == "TRADED":
        return OrderStatus.FILLED
    if s == "PART_TRADED":
        return OrderStatus.PARTIALLY_FILLED
    if s in ("CANCELLED", "EXPIRED"):
        return OrderStatus.CANCELLED
    if s == "REJECTED":
        return OrderStatus.REJECTED
    if s == "TRANSIT":
        return OrderStatus.SUBMITTING
    if s in _WORKING:
        return OrderStatus.PARTIALLY_FILLED if filled > 0 else OrderStatus.ACKNOWLEDGED
    return OrderStatus.UNKNOWN  # CLOSED (CO/BO legs) and anything new: ask, never guess


def _map_error(status: int, body: Any, text: str) -> AdapterError | None:
    code, message = str(status), text[:200]
    if isinstance(body, dict):
        code = str(body.get("errorCode") or body.get("error_code") or code)
        message = str(body.get("errorMessage") or body.get("error_message") or message)
    if status in (401, 403) or code in ("DH-901", "DH-902"):
        return AuthError(f"Dhan rejected the credentials/session: {message} ({code})")
    if code == "DH-904":
        return RateLimitError(message, timedelta(seconds=1))
    if status in (400, 404, 422) or code in ("DH-903", "DH-905", "DH-906"):
        return OrderRejectedError(message, code)
    return None


class DhanAdapter(RestBrokerAdapter):
    name = "dhan"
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
    max_ref_length = 30  # documented correlationId limit

    def __init__(
        self,
        client_id: str,
        access_token: Secret,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Clock | None = None,
        limiter: RateLimiter | None = None,
        poll_seconds: float = 2.0,
        guard_duplicates: bool = True,
        master_url: str = MASTER_URL,
    ) -> None:
        super().__init__(clock=clock, poll_seconds=poll_seconds, guard_duplicates=guard_duplicates)
        self.client_id, self._token, self._master_url = client_id, access_token, master_url
        self._token_index: dict[str, InstrumentSpec] = {}
        # Quotes are documented at 1 request/second; orders and the rest are not documented (UNVERIFIED).
        shared = limiter or RateLimiter(
            {
                "default": RateSpec(Decimal("5"), 5),
                "orders": RateSpec(Decimal("5"), 5),
                "quotes": RateSpec(Decimal("1"), 1),
            }
        )

        def headers() -> dict[str, str]:
            return {
                "access-token": access_token.reveal(),
                "client-id": client_id,
                "Accept": "application/json",
            }

        self._rest = RestClient(
            API_URL, headers=headers, limiter=shared, error_mapper=_map_error, transport=transport
        )
        self._http = httpx.AsyncClient(transport=transport, timeout=60)

    @property
    def session_expires_at(self) -> datetime:
        return jwt_expiry(self._token.reveal()) or next_daily_expiry(self._clock.now(), time(0, 0))

    async def aclose(self) -> None:
        self._connected = False
        await self._rest.aclose()
        await self._http.aclose()

    async def _call(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        params: dict[str, Any] | None = None,
        endpoint: str = "default",
        mutating: bool = False,
    ) -> Any:
        return await self._rest.request(
            method,
            f"{_P}{path}",
            json_body=body,
            params=params,
            endpoint=endpoint,
            mutating=mutating,
        )

    # ------------------------------------------------------------------ session
    async def _login(self) -> None:
        if self._clock.now() >= self.session_expires_at:
            raise AuthError("the Dhan access token has expired: generate a new one")
        await self._call("GET", "/fundlimit")

    async def _ping(self) -> HealthStatus:
        await self._call("GET", "/fundlimit")
        return HealthStatus(
            ok=True,
            detail="Dhan session valid",
            checked_at=self._clock.now(),
            session_expires_at=self.session_expires_at,
        )

    async def _account(self) -> AccountSummary:
        d = await self._call("GET", "/fundlimit")
        available = to_decimal(d["availabelBalance"])  # [sic] as documented
        used = to_decimal(d.get("utilizedAmount") or 0)
        return AccountSummary(
            account_id=self.client_id,
            broker=self.name,
            equity=Money(amount=available + used, currency="INR"),
            cash=Money(amount=available, currency="INR"),
            margin_used=Money(amount=used, currency="INR"),
            margin_available=Money(amount=max(ZERO, available), currency="INR"),
            as_of=self._clock.now(),
        )

    def _spec_for(self, security_id: Any) -> InstrumentSpec | None:
        return self._token_index.get(str(security_id))

    async def _positions(self) -> list[Position]:
        out: list[Position] = []
        for r in (await self._call("GET", "/positions")) or []:
            qty = to_decimal(r["netQty"])
            if qty == 0:
                continue
            spec = self._spec_for(r["securityId"])
            if spec is None:
                raise AdapterError(
                    f"position in {r.get('tradingSymbol')} is not in the instrument master; refresh it"
                )
            out.append(
                Position(
                    instrument=spec.instrument,
                    quantity=qty,
                    avg_price=to_decimal(r.get("costPrice") or r.get("buyAvg") or 0),
                    mark_price=None,
                    product=_PRODUCT_BACK.get(str(r.get("productType")), ProductType.CNC),
                    broker=self.name,
                    account_id=self.client_id,
                    updated_at=self._clock.now(),
                )
            )
        return out

    def _to_order(self, r: dict[str, Any]) -> BrokerOrder:
        qty, filled = to_decimal(r["quantity"]), to_decimal(r.get("filledQty") or 0)
        spec = self._spec_for(r["securityId"])
        tag = str(r["correlationId"]) if r.get("correlationId") else None
        otype = _TYPE_BACK.get(str(r.get("orderType")), OrderType.LIMIT)
        price = to_decimal(r["price"]) if r.get("price") else None
        trig = to_decimal(r["triggerPrice"]) if r.get("triggerPrice") else None
        raw = str(r.get("orderStatus") or "")
        return BrokerOrder(
            client_order_id=tag,
            client_ref=tag,
            broker_order_id=str(r["orderId"]),
            status=status_for(raw, filled),
            instrument_key=spec.key if spec else f"UNKNOWN:{r.get('tradingSymbol')}",
            side=Side.BUY if str(r["transactionType"]).upper() == "BUY" else Side.SELL,
            order_type=otype,
            quantity=qty,
            filled_quantity=min(filled, qty),
            avg_fill_price=to_decimal(r["averageTradedPrice"])
            if filled > 0 and r.get("averageTradedPrice")
            else None,
            limit_price=price if otype in (OrderType.LIMIT, OrderType.STOP_LIMIT) else None,
            stop_price=trig,
            time_in_force=TimeInForce.IOC if r.get("validity") == "IOC" else TimeInForce.DAY,
            reject_reason=str(r["omsErrorDescription"])
            if raw.upper() == "REJECTED" and r.get("omsErrorDescription")
            else None,
            updated_at=parse_ist(r["updateTime"]) if r.get("updateTime") else self._clock.now(),
            raw_status=raw,
        )

    async def _open_orders(self) -> list[BrokerOrder]:
        live = {OrderStatus.SUBMITTING, OrderStatus.ACKNOWLEDGED, OrderStatus.PARTIALLY_FILLED}
        rows = (await self._call("GET", "/orders")) or []
        return [o for o in (self._to_order(r) for r in rows) if o.status in live]

    async def _order_by_ref(self, ref: str) -> BrokerOrder | None:
        try:
            row = await self._call("GET", f"/orders/external/{ref}")
        except OrderRejectedError as exc:
            if exc.code in (
                "404",
                "DH-905",
                "DH-907",
            ):  # not found (UNVERIFIED which one Dhan uses)
                return None
            raise
        if isinstance(row, list):
            row = row[0] if row else None
        return self._to_order(row) if row else None

    def _validate(self, req: OrderRequest) -> None:
        if (
            req.order_type not in _TYPE
            or req.time_in_force not in (TimeInForce.DAY, TimeInForce.IOC)
            or req.product not in _PRODUCT
        ):
            raise OrderRejectedError("order shape not mapped for Dhan", "UNSUPPORTED")
        if req.instrument.key not in self._specs:
            raise OrderRejectedError(
                f"{req.instrument.key} is not in the instrument master", "UNKNOWN"
            )

    @staticmethod
    def _venue(spec: InstrumentSpec) -> tuple[str, str]:
        segment, security_id = spec.tokens["dhan"].split("|", 1)
        return segment, security_id

    async def _place(self, req: OrderRequest, ref: str) -> OrderAck:
        spec = self._specs[req.instrument.key]
        segment, security_id = self._venue(spec)
        body = {
            "dhanClientId": self.client_id,
            "correlationId": ref,
            "transactionType": req.side.value,
            "exchangeSegment": segment,
            "productType": _PRODUCT[req.product],
            "orderType": _TYPE[req.order_type],
            "validity": "IOC" if req.time_in_force is TimeInForce.IOC else "DAY",
            "securityId": security_id,
            "quantity": int(req.quantity),
            "disclosedQuantity": 0,
            "price": wire_number(req.limit_price) if req.limit_price is not None else 0,
            "triggerPrice": wire_number(req.stop_price) if req.stop_price is not None else 0,
            "afterMarketOrder": False,
        }
        res = await self._call("POST", "/orders", body=body, endpoint="orders", mutating=True)
        if not isinstance(res, dict) or not res.get("orderId"):
            raise AmbiguousError("Dhan answered the order without an orderId: the order may exist")
        return OrderAck(
            client_order_id=req.client_order_id,
            broker_order_id=str(res["orderId"]),
            status=OrderStatus.ACKNOWLEDGED,
            received_at=self._clock.now(),
        )

    async def _modify(self, broker_order_id: str, changes: OrderChanges) -> OrderAck:
        cur = await self._call("GET", f"/orders/{broker_order_id}")
        if isinstance(cur, list):
            cur = cur[0] if cur else None
        if not cur:
            raise OrderRejectedError("order not found", "404")
        body = {
            "dhanClientId": self.client_id,
            "orderId": broker_order_id,
            "orderType": cur["orderType"],
            "legName": "ENTRY_LEG",
            "quantity": int(changes.quantity)
            if changes.quantity is not None
            else int(cur["quantity"]),
            "price": wire_number(changes.limit_price)
            if changes.limit_price is not None
            else wire_number(cur.get("price") or 0),
            "disclosedQuantity": 0,
            "triggerPrice": wire_number(changes.stop_price)
            if changes.stop_price is not None
            else wire_number(cur.get("triggerPrice") or 0),
            "validity": cur.get("validity", "DAY"),
        }
        res = await self._call(
            "PUT", f"/orders/{broker_order_id}", body=body, endpoint="orders", mutating=True
        )
        return OrderAck(
            client_order_id="",
            broker_order_id=str((res or {}).get("orderId", broker_order_id)),
            status=OrderStatus.ACKNOWLEDGED,
            received_at=self._clock.now(),
        )

    async def _cancel(self, broker_order_id: str) -> None:
        await self._call("DELETE", f"/orders/{broker_order_id}", endpoint="orders", mutating=True)

    async def _fills(self, since: datetime) -> list[Fill]:
        book = {str(r["orderId"]): r for r in (await self._call("GET", "/orders")) or []}
        out: list[Fill] = []
        for t in (await self._call("GET", "/trades")) or []:
            when = parse_ist(t["exchangeTime"]) if t.get("exchangeTime") else self._clock.now()
            spec = self._spec_for(t["securityId"])
            if spec is None or when < since:
                continue
            order = book.get(str(t["orderId"]))
            out.append(
                Fill(
                    fill_id=str(t["exchangeTradeId"]),
                    broker=self.name,
                    client_order_id=str(order["correlationId"])
                    if order and order.get("correlationId")
                    else None,
                    broker_order_id=str(t["orderId"]),
                    instrument_key=spec.key,
                    side=Side.BUY if str(t["transactionType"]).upper() == "BUY" else Side.SELL,
                    quantity=to_decimal(t["tradedQuantity"]),
                    price=to_decimal(t["tradedPrice"]),
                    exchange_ts=when,
                    receive_ts=self._clock.now(),
                )
            )
        return out

    async def _quotes(self, instruments: Sequence[Instrument]) -> list[Quote]:
        wanted: dict[str, list[int]] = {}
        for i in instruments:
            spec = self._specs.get(i.key)
            if spec is not None:
                segment, sid = self._venue(spec)
                wanted.setdefault(segment, []).append(int(sid))
        if not wanted:
            return []
        data = (await self._call("POST", "/marketfeed/quote", body=wanted, endpoint="quotes")).get(
            "data"
        ) or {}
        now, out = self._clock.now(), []
        for rows in data.values():
            for sid, row in rows.items():
                spec = self._spec_for(sid)
                if spec is None:
                    continue
                depth = row.get("depth") or {}
                bid, ask = (depth.get("buy") or [{}])[0], (depth.get("sell") or [{}])[0]
                out.append(
                    Quote(
                        instrument_key=spec.key,
                        bid=to_decimal(bid["price"]) if bid.get("price") else None,
                        ask=to_decimal(ask["price"]) if ask.get("price") else None,
                        last=to_decimal(row["last_price"])
                        if row.get("last_price") is not None
                        else None,
                        bid_size=to_decimal(bid["quantity"])
                        if bid.get("quantity") is not None
                        else None,
                        ask_size=to_decimal(ask["quantity"])
                        if ask.get("quantity") is not None
                        else None,
                        exchange_ts=now,
                        receive_ts=now,
                    )
                )
        return out

    async def _bars(
        self, inst: Instrument, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        spec = self._specs[inst.key]
        segment, sid = self._venue(spec)
        itype = {AssetClass.EQUITY: "EQUITY", AssetClass.FUTURE: "FUTIDX"}.get(
            spec.instrument.asset_class, "OPTIDX"
        )  # stock vs index derivatives: UNVERIFIED which value the API wants
        base = {"securityId": sid, "exchangeSegment": segment, "instrument": itype, "oi": False}
        if tf is Timeframe.D1:
            res = await self._call(
                "POST",
                "/charts/historical",
                body={
                    **base,
                    "fromDate": start.date().isoformat(),
                    "toDate": end.date().isoformat(),
                },
            )
        else:
            interval = _INTERVALS.get(tf)
            if interval is None:
                raise AdapterError(
                    f"Dhan history offers 1/5/15/60-minute and daily bars, not {tf.value}"
                )
            fmt = "%Y-%m-%d %H:%M:%S"
            res = await self._call(
                "POST",
                "/charts/intraday",
                body={
                    **base,
                    "interval": str(interval),
                    "fromDate": start.strftime(fmt),
                    "toDate": end.strftime(fmt),
                },
            )
        now = self._clock.now()
        opens, highs, lows, closes = res["open"], res["high"], res["low"], res["close"]
        vols, stamps = res.get("volume") or [0] * len(opens), res["timestamp"]
        return [
            Bar(
                instrument_key=inst.key,
                timeframe=tf,
                open=to_decimal(o),
                high=to_decimal(h),
                low=to_decimal(low),
                close=to_decimal(c),
                volume=to_decimal(v),
                exchange_ts=parse_ist(t),
                receive_ts=now,
            )
            for o, h, low, c, v, t in zip(opens, highs, lows, closes, vols, stamps, strict=True)
        ]

    async def _master(self) -> list[InstrumentSpec]:
        try:
            response = await self._http.get(self._master_url)
        except httpx.TransportError as exc:
            raise TransientError(f"instrument master: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise TransientError(f"instrument master: HTTP {response.status_code}")
        today, specs = self._clock.now().date(), []
        for row in csv.DictReader(io.StringIO(response.text)):
            spec = self._spec_from_row(row, today)
            if spec is not None:
                specs.append(spec)
        self._token_index = {s.tokens["dhan"].split("|", 1)[1]: s for s in specs}
        return specs

    def _spec_from_row(self, row: dict[str, str], today: date) -> InstrumentSpec | None:
        exch, seg = row.get("SEM_EXM_EXCH_ID", ""), row.get("SEM_SEGMENT", "")
        segment, itype = (
            _SEGMENT.get((exch, seg)),
            _INSTRUMENT_TYPE.get(row.get("SEM_INSTRUMENT_NAME", "")),
        )
        if segment is None or itype is None:
            return None
        symbol = row.get("SEM_TRADING_SYMBOL", "").strip()
        if itype == "OPT":
            itype = row.get("SEM_OPTION_TYPE", "").strip().upper()  # CE / PE
        expiry = None
        if itype != "EQ":
            try:
                expiry = datetime.fromisoformat(row["SEM_EXPIRY_DATE"].strip()).date()
            except (KeyError, ValueError):
                return None
        strike = row.get("SEM_STRIKE_PRICE", "").strip()
        return make_spec(
            broker=self.name,
            exchange="NFO" if segment == "NSE_FNO" else exch,
            itype=itype,
            symbol=symbol,
            as_of=today,
            native_key="dhan",
            native_id=f"{segment}|{row['SEM_SMST_SECURITY_ID'].strip()}",
            name=row.get("SEM_CUSTOM_SYMBOL") or None,
            underlying=symbol.split("-")[0] if itype != "EQ" else None,
            lot=row.get("SEM_LOT_UNITS", "").strip() or 1,
            tick=_tick(row.get("SEM_TICK_SIZE", "")),
            expiry=expiry,
            strike=strike if strike not in ("", "-0.01", "0.0") else None,
        )


def _tick(raw: str) -> str | None:
    """Dhan's tick size is given in paise (e.g. 5.0000 for Rs 0.05): UNVERIFIED unit, so convert and bound it."""
    text = raw.strip()
    if not text:
        return None
    value = Decimal(text) / 100
    return str(value) if value > 0 else None
