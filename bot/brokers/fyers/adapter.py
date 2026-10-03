"""Fyers API v3 adapter (India: NSE/BSE cash, NSE F&O).

Docs status 2026-10-02: myapi.fyers.in/docsv3 and the community posts could **not be fetched** (404 / client-rendered page).
Only the Go SDK README and a search summary were readable.  Confirmed by those: base ``https://api-t1.fyers.in/api/v3``;
order fields ``symbol`` (``NSE:SBIN-EQ``), ``qty``, ``type``, ``side`` (1 buy), ``productType`` (CNC/INTRADAY/MARGIN/MTF),
``limitPrice``, ``stopPrice``, ``validity`` (DAY...), ``disclosedQty``, ``offlineOrder``, ``stopLoss``/``takeProfit`` (offsets);
modify takes an order ``id``; the websocket authorises with ``appId:accessToken``.  **Everything else is from the adapter
author's memory and UNVERIFIED** (see docs/brokers/fyers.md): paths, order-type/side/status codes, the ``orderTag`` rules, the
response shapes and the symbol-master columns.  Do not trade real money until each is checked against a live account.
"""

from __future__ import annotations

import csv
import io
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
    OrderChanges,
    OrderRejectedError,
    RateLimitError,
    TransientError,
)
from bot.brokers.http import RestClient
from bot.brokers.india import make_spec, next_daily_expiry, parse_ist
from bot.brokers.ratelimit import RateLimiter, RateSpec
from bot.brokers.restbase import RestBrokerAdapter
from bot.brokers.wire import wire_number
from bot.core.clock import Clock
from bot.core.decimals import ZERO, to_decimal
from bot.core.enums import (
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

__all__ = ["FyersAdapter"]

API_URL = "https://api-t1.fyers.in"
MASTER_URL = "https://public.fyers.in/sym_details/{segment}.csv"
_P = "/api/v3"
_TYPE = {OrderType.LIMIT: 1, OrderType.MARKET: 2, OrderType.STOP: 3, OrderType.STOP_LIMIT: 4}
_TYPE_BACK = {v: k for k, v in _TYPE.items()}
_PRODUCT = {ProductType.CNC: "CNC", ProductType.MIS: "INTRADAY", ProductType.NRML: "MARGIN"}
_PRODUCT_BACK = {v: k for k, v in _PRODUCT.items()}
_RESOLUTION = {
    Timeframe.M1: "1",
    Timeframe.M5: "5",
    Timeframe.M15: "15",
    Timeframe.M30: "30",
    Timeframe.H1: "60",
    Timeframe.D1: "D",
}
_SEGMENTS = {"NSE": "NSE_CM", "NFO": "NSE_FO", "BSE": "BSE_CM"}
_AUTH_WORDS = ("token", "authenticate", "unauthor", "expired")


def status_for(code: int | None, filled: Decimal) -> OrderStatus:
    """UNVERIFIED codes: 1 cancelled, 2 traded, 4 transit, 5 rejected, 6 pending."""
    if code == 2:
        return OrderStatus.FILLED
    if code == 1:
        return OrderStatus.CANCELLED
    if code == 5:
        return OrderStatus.REJECTED
    if code == 4:
        return OrderStatus.SUBMITTING
    if code == 6:
        return OrderStatus.PARTIALLY_FILLED if filled > 0 else OrderStatus.ACKNOWLEDGED
    return OrderStatus.UNKNOWN  # unrecognised -> status query, never a guess


def _map_error(status: int, body: Any, text: str) -> AdapterError | None:
    if not isinstance(body, dict):
        return None
    message, code = str(body.get("message") or text[:200]), str(body.get("code", status))
    if status in (401, 403) or any(w in message.lower() for w in _AUTH_WORDS):
        return AuthError(f"Fyers rejected the session: {message}")
    if status in (400, 422):
        return OrderRejectedError(message, code)
    return None


def _tag(value: Any) -> str | None:
    """Fyers echoes tags with a ``<n>:`` prefix (UNVERIFIED): keep what we sent."""
    if not value:
        return None
    return str(value).split(":", 1)[-1]


class FyersAdapter(RestBrokerAdapter):
    name = "fyers"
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
    max_ref_length = 20  # UNVERIFIED (alphanumeric, ~20)

    def __init__(
        self,
        app_id: str,
        access_token: Secret,
        *,
        token_issued_at: datetime,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Clock | None = None,
        limiter: RateLimiter | None = None,
        poll_seconds: float = 2.0,
        guard_duplicates: bool = True,
        master_url: str = MASTER_URL,
        segments: Sequence[str] = ("NSE", "NFO", "BSE"),
    ) -> None:
        super().__init__(clock=clock, poll_seconds=poll_seconds, guard_duplicates=guard_duplicates)
        self._app_id, self._token, self.token_issued_at = app_id, access_token, token_issued_at
        self._master_url, self._segments = master_url, tuple(segments)
        self._token_index: dict[str, InstrumentSpec] = {}
        shared = limiter or RateLimiter(
            {"default": RateSpec(Decimal("5"), 8), "orders": RateSpec(Decimal("5"), 5)}
        )

        def headers() -> dict[str, str]:
            return {
                "Authorization": f"{app_id}:{access_token.reveal()}",
                "Accept": "application/json",
            }

        self._rest = RestClient(
            API_URL, headers=headers, limiter=shared, error_mapper=_map_error, transport=transport
        )
        self._http = httpx.AsyncClient(transport=transport, timeout=60)

    @property
    def session_expires_at(self) -> datetime:
        return next_daily_expiry(self.token_issued_at, time(6, 0))  # UNVERIFIED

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
    ) -> dict[str, Any]:
        res = await self._rest.request(
            method, path, json_body=body, params=params, endpoint=endpoint, mutating=mutating
        )
        if not isinstance(res, dict):
            cls = AmbiguousError if mutating else TransientError
            raise cls("Fyers returned a non-JSON answer")
        if res.get("s") == "ok":
            return res
        message, code = str(res.get("message") or "request failed"), str(res.get("code", ""))
        if any(w in message.lower() for w in _AUTH_WORDS):
            raise AuthError(f"Fyers rejected the session: {message}")
        if ("limit" in message.lower() and "rate" in message.lower()) or code == "429":
            raise RateLimitError(message, timedelta(seconds=1))
        if mutating and not code:
            raise AmbiguousError(f"Fyers said '{message}' without a code: the order may exist")
        raise OrderRejectedError(message, code or "REJECTED")

    # ------------------------------------------------------------------ session
    async def _login(self) -> None:
        if self._clock.now() >= self.session_expires_at:
            raise AuthError("the Fyers access token has expired: log in again")
        await self._call("GET", f"{_P}/profile")

    async def _ping(self) -> HealthStatus:
        await self._call("GET", f"{_P}/profile")
        return HealthStatus(
            ok=True,
            detail="Fyers session valid",
            checked_at=self._clock.now(),
            session_expires_at=self.session_expires_at,
        )

    async def _account(self) -> AccountSummary:
        rows = (await self._call("GET", f"{_P}/funds")).get("fund_limit") or []
        by_title = {
            str(r.get("title", "")).strip().lower(): to_decimal(r["equityAmount"]) for r in rows
        }
        total = by_title.get("total balance")
        available = by_title.get("available balance")
        used = by_title.get("utilized amount", ZERO)
        if total is None or available is None:
            raise AdapterError("Fyers funds response lacks Total/Available Balance rows")
        return AccountSummary(
            account_id=self._app_id,
            broker=self.name,
            equity=Money(amount=total, currency="INR"),
            cash=Money(amount=available, currency="INR"),
            margin_used=Money(amount=used, currency="INR"),
            margin_available=Money(amount=max(ZERO, available), currency="INR"),
            as_of=self._clock.now(),
        )

    def _spec_for(self, symbol: str) -> InstrumentSpec | None:
        return self._token_index.get(symbol)

    async def _positions(self) -> list[Position]:
        out: list[Position] = []
        for r in (await self._call("GET", f"{_P}/positions")).get("netPositions") or []:
            qty = to_decimal(r["netQty"])
            if qty == 0:
                continue
            spec = self._spec_for(str(r["symbol"]))
            if spec is None:
                raise AdapterError(
                    f"position in {r['symbol']} is not in the symbol master; refresh it"
                )
            out.append(
                Position(
                    instrument=spec.instrument,
                    quantity=qty,
                    avg_price=to_decimal(r.get("netAvg") or r.get("avgPrice") or 0),
                    mark_price=to_decimal(r["ltp"]) if r.get("ltp") else None,
                    product=_PRODUCT_BACK.get(str(r.get("productType")), ProductType.CNC),
                    broker=self.name,
                    account_id=self._app_id,
                    updated_at=self._clock.now(),
                )
            )
        return out

    def _to_order(self, r: dict[str, Any]) -> BrokerOrder:
        qty, filled = to_decimal(r["qty"]), to_decimal(r.get("filledQty") or 0)
        spec = self._spec_for(str(r["symbol"]))
        tag = _tag(r.get("orderTag"))
        otype = _TYPE_BACK.get(int(r.get("type", 1)), OrderType.LIMIT)
        limit = to_decimal(r["limitPrice"]) if r.get("limitPrice") else None
        stop = to_decimal(r["stopPrice"]) if r.get("stopPrice") else None
        code = int(r["status"]) if r.get("status") is not None else None
        return BrokerOrder(
            client_order_id=tag,
            client_ref=tag,
            broker_order_id=str(r["id"]),
            status=status_for(code, filled),
            instrument_key=spec.key if spec else f"UNKNOWN:{r['symbol']}",
            side=Side.BUY if int(r["side"]) == 1 else Side.SELL,
            order_type=otype,
            quantity=qty,
            filled_quantity=min(filled, qty),
            avg_fill_price=to_decimal(r["tradedPrice"])
            if filled > 0 and r.get("tradedPrice")
            else None,
            limit_price=limit if otype in (OrderType.LIMIT, OrderType.STOP_LIMIT) else None,
            stop_price=stop,
            time_in_force=TimeInForce.IOC if r.get("orderValidity") == "IOC" else TimeInForce.DAY,
            reject_reason=str(r["message"]) if code == 5 and r.get("message") else None,
            updated_at=parse_ist(r["orderDateTime"])
            if r.get("orderDateTime")
            else self._clock.now(),
            raw_status=str(r.get("status")),
        )

    async def _book(self) -> list[dict[str, Any]]:
        return (await self._call("GET", f"{_P}/orders")).get("orderBook") or []

    async def _open_orders(self) -> list[BrokerOrder]:
        live = {OrderStatus.SUBMITTING, OrderStatus.ACKNOWLEDGED, OrderStatus.PARTIALLY_FILLED}
        return [o for o in (self._to_order(r) for r in await self._book()) if o.status in live]

    async def _order_by_ref(self, ref: str) -> BrokerOrder | None:
        for r in await self._book():
            if _tag(r.get("orderTag")) == ref:
                return self._to_order(r)
        return None

    def _validate(self, req: OrderRequest) -> None:
        if (
            req.order_type not in _TYPE
            or req.time_in_force not in (TimeInForce.DAY, TimeInForce.IOC)
            or req.product not in _PRODUCT
        ):
            raise OrderRejectedError("order shape not mapped for Fyers", "UNSUPPORTED")
        if req.instrument.key not in self._specs:
            raise OrderRejectedError(f"{req.instrument.key} is not in the symbol master", "UNKNOWN")

    @staticmethod
    def _symbol(spec: InstrumentSpec) -> str:
        return spec.tokens["fyers"]

    async def _place(self, req: OrderRequest, ref: str) -> OrderAck:
        spec = self._specs[req.instrument.key]
        body = {
            "symbol": self._symbol(spec),
            "qty": int(req.quantity),
            "type": _TYPE[req.order_type],
            "side": 1 if req.side is Side.BUY else -1,
            "productType": _PRODUCT[req.product],
            "limitPrice": wire_number(req.limit_price) if req.limit_price is not None else 0,
            "stopPrice": wire_number(req.stop_price) if req.stop_price is not None else 0,
            "validity": "IOC" if req.time_in_force is TimeInForce.IOC else "DAY",
            "disclosedQty": 0,
            "offlineOrder": False,
            "orderTag": ref,
        }
        res = await self._call(
            "POST", f"{_P}/orders/sync", body=body, endpoint="orders", mutating=True
        )
        return OrderAck(
            client_order_id=req.client_order_id,
            broker_order_id=str(res["id"]),
            status=OrderStatus.ACKNOWLEDGED,
            received_at=self._clock.now(),
        )

    async def _modify(self, broker_order_id: str, changes: OrderChanges) -> OrderAck:
        body: dict[str, Any] = {"id": broker_order_id}
        if changes.limit_price is not None:
            body["limitPrice"] = wire_number(changes.limit_price)
        if changes.stop_price is not None:
            body["stopPrice"] = wire_number(changes.stop_price)
        if changes.quantity is not None:
            body["qty"] = int(changes.quantity)
        res = await self._call(
            "PATCH", f"{_P}/orders/sync", body=body, endpoint="orders", mutating=True
        )
        return OrderAck(
            client_order_id="",
            broker_order_id=str(res.get("id", broker_order_id)),
            status=OrderStatus.ACKNOWLEDGED,
            received_at=self._clock.now(),
        )

    async def _cancel(self, broker_order_id: str) -> None:
        await self._call(
            "DELETE",
            f"{_P}/orders/sync",
            body={"id": broker_order_id},
            endpoint="orders",
            mutating=True,
        )

    async def _fills(self, since: datetime) -> list[Fill]:
        book = {str(r["id"]): r for r in await self._book()}
        out: list[Fill] = []
        for t in (await self._call("GET", f"{_P}/tradebook")).get("tradeBook") or []:
            when = parse_ist(t["orderDateTime"]) if t.get("orderDateTime") else self._clock.now()
            spec = self._spec_for(str(t["symbol"]))
            if spec is None or when < since:
                continue
            order = book.get(str(t["orderNumber"]))
            tag = _tag(t.get("orderTag")) or (_tag(order.get("orderTag")) if order else None)
            out.append(
                Fill(
                    fill_id=str(t["tradeNumber"]),
                    broker=self.name,
                    client_order_id=tag,
                    broker_order_id=str(t["orderNumber"]),
                    instrument_key=spec.key,
                    side=Side.BUY if int(t["side"]) == 1 else Side.SELL,
                    quantity=to_decimal(t["tradedQty"]),
                    price=to_decimal(t["tradePrice"]),
                    exchange_ts=when,
                    receive_ts=self._clock.now(),
                )
            )
        return out

    async def _quotes(self, instruments: Sequence[Instrument]) -> list[Quote]:
        symbols = [self._symbol(self._specs[i.key]) for i in instruments if i.key in self._specs]
        if not symbols:
            return []
        res = await self._call("GET", "/data/quotes", params={"symbols": ",".join(symbols)})
        now, out = self._clock.now(), []
        for row in res.get("d") or []:
            v, spec = row.get("v") or {}, self._spec_for(str(row.get("n")))
            if spec is None or row.get("s") != "ok":
                continue
            out.append(
                Quote(
                    instrument_key=spec.key,
                    bid=to_decimal(v["bid"]) if v.get("bid") else None,
                    ask=to_decimal(v["ask"]) if v.get("ask") else None,
                    last=to_decimal(v["lp"]) if v.get("lp") is not None else None,
                    bid_size=None,
                    ask_size=None,
                    exchange_ts=parse_ist(v["tt"]) if v.get("tt") else now,
                    receive_ts=now,
                )
            )
        return out

    async def _bars(
        self, inst: Instrument, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        resolution = _RESOLUTION.get(tf)
        if resolution is None:
            raise AdapterError(
                f"Fyers history offers 1/5/15/30/60-minute and daily bars, not {tf.value}"
            )
        res = await self._call(
            "GET",
            "/data/history",
            params={
                "symbol": self._symbol(self._specs[inst.key]),
                "resolution": resolution,
                "date_format": 0,
                "range_from": int(start.timestamp()),
                "range_to": int(end.timestamp()),
                "cont_flag": 1,
            },
        )
        now = self._clock.now()
        return [
            Bar(
                instrument_key=inst.key,
                timeframe=tf,
                open=to_decimal(c[1]),
                high=to_decimal(c[2]),
                low=to_decimal(c[3]),
                close=to_decimal(c[4]),
                volume=to_decimal(c[5] or 0),
                exchange_ts=parse_ist(c[0]),
                receive_ts=now,
            )
            for c in res.get("candles") or []
        ]

    async def _master(self) -> list[InstrumentSpec]:
        today, specs = self._clock.now().date(), []
        for seg in self._segments:
            url = self._master_url.format(segment=_SEGMENTS[seg])
            try:
                response = await self._http.get(url)
            except httpx.TransportError as exc:
                raise TransientError(f"symbol master: {type(exc).__name__}") from exc
            if response.status_code != 200:
                raise TransientError(f"symbol master {seg}: HTTP {response.status_code}")
            for row in csv.reader(io.StringIO(response.text)):
                spec = self._spec_from_row(row, seg, today)
                if spec is not None:
                    specs.append(spec)
        self._token_index = {s.tokens["fyers"]: s for s in specs}
        return specs

    def _spec_from_row(self, r: list[str], seg: str, today: date) -> InstrumentSpec | None:
        """Columns (UNVERIFIED): 1 name, 3 lot, 4 tick, 8 expiry epoch, 9 ticker, 13 underlying, 15 strike, 16 option type."""
        if len(r) < 17:
            return None
        ticker = r[9].strip()
        exchange, _, rest = ticker.partition(":")
        if exchange not in {"NSE", "BSE"}:
            return None
        option = r[16].strip().upper()
        if option in ("CE", "PE"):
            itype, symbol = option, rest
        elif rest.endswith("FUT"):
            itype, symbol = "FUT", rest
        elif rest.endswith("-EQ") and seg in ("NSE", "BSE"):
            itype, symbol = "EQ", rest.removesuffix("-EQ")
        else:
            return None
        expiry = (
            datetime.fromtimestamp(int(r[8]), UTC).date()
            if r[8].strip().isdigit() and itype != "EQ"
            else None
        )
        strike = (
            r[15].strip() if itype in ("CE", "PE") and r[15].strip() not in ("", "-1.0") else None
        )
        return make_spec(
            broker=self.name,
            exchange="NFO" if seg == "NFO" else exchange,
            itype=itype,
            symbol=symbol,
            as_of=today,
            native_key="fyers",
            native_id=ticker,
            name=r[1] or None,
            underlying=r[13] or None,
            lot=r[3] or 1,
            tick=r[4] or None,
            expiry=expiry,
            strike=strike,
        )
