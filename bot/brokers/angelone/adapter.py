"""Angel One SmartAPI adapter (India: NSE/BSE cash, NSE F&O).

Docs read 2026-10-02 (smartapi.angelone.in/docs: Orders, Login).  The pages returned only summaries, so the
endpoint paths, request bodies and response shapes below are largely from the adapter author's knowledge and are
**UNVERIFIED**: confirm each against a live account with small orders before relying on this adapter.

What the pages did state: order placement takes ``variety`` (NORMAL/STOPLOSS/AMO), ``tradingsymbol``, ``symboltoken``,
``transactiontype``, ``exchange``, ``ordertype`` (MARKET/LIMIT/STOPLOSS_LIMIT/STOPLOSS_MARKET), ``producttype``
(DELIVERY/INTRADAY/CARRYFORWARD), ``duration`` (DAY/IOC), ``price``, ``quantity`` and an optional ``ordertag``; the response
carries ``data.orderid`` and ``uniqueorderid``; requests need the headers ``X-UserType``, ``X-SourceID``,
``X-ClientLocalIP``, ``X-ClientPublicIP``, ``X-MACAddress``, ``Authorization: Bearer <jwt>`` and ``X-PrivateKey``; login is
``loginByPassword`` with client code, password and **TOTP** (the customer logs in; this adapter takes the resulting tokens
and never stores or automates the password); a refresh endpoint exists; SEBI static-IP rules apply.

Behaviour worth knowing: SmartAPI answers **HTTP 200 with ``status: false``** for most business errors, so every response
body is checked, and error codes are classified (``AG8001``/``AG8002``/``AG8003`` token problems -> ``AuthError``; rate
text -> ``RateLimitError``; anything else on a mutating call -> rejected).  An unclear failure on a mutating call is
``AmbiguousError`` (the order may exist).
"""

from __future__ import annotations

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
from bot.brokers.india import jwt_expiry, make_spec, next_daily_expiry, parse_broker_time, parse_ist
from bot.brokers.ratelimit import RateLimiter, RateSpec
from bot.brokers.restbase import RestBrokerAdapter
from bot.core.clock import Clock
from bot.core.dataio import parse_json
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

__all__ = ["AngelOneAdapter"]

BASE_URL = "https://apiconnect.angelone.in"
SCRIP_MASTER_URL = (
    "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
)
_P = "/rest/secure/angelbroking"
_TYPE = {
    OrderType.MARKET: "MARKET",
    OrderType.LIMIT: "LIMIT",
    OrderType.STOP: "STOPLOSS_MARKET",
    OrderType.STOP_LIMIT: "STOPLOSS_LIMIT",
}
_TYPE_BACK = {v: k for k, v in _TYPE.items()}
_PRODUCT = {
    ProductType.CNC: "DELIVERY",
    ProductType.MIS: "INTRADAY",
    ProductType.NRML: "CARRYFORWARD",
}
_PRODUCT_BACK = {v: k for k, v in _PRODUCT.items()}
_DURATION = {TimeInForce.DAY: "DAY", TimeInForce.IOC: "IOC"}
_WORKING = {
    "open",
    "trigger pending",
    "modified",
    "amo submitted",
    "modify pending",
    "cancel pending",
    "after market order req received",
}
_INTERIM = {"pending", "validation pending", "put order req received", "open pending"}
_AUTH_CODES = {"AG8001", "AG8002", "AG8003", "AB8050", "AB8051"}
_INSTRUMENT_TYPES = {
    "": "EQ",
    "EQ": "EQ",
    "FUTIDX": "FUT",
    "FUTSTK": "FUT",
    "OPTIDX": "OPT",
    "OPTSTK": "OPT",
}


def status_for(raw: str, filled: Decimal) -> OrderStatus:
    s = raw.strip().lower()
    if s == "complete":
        return OrderStatus.FILLED
    if s == "cancelled":
        return OrderStatus.CANCELLED
    if s == "rejected":
        return OrderStatus.REJECTED
    if s in _INTERIM:
        return OrderStatus.SUBMITTING
    if s in _WORKING:
        return OrderStatus.PARTIALLY_FILLED if filled > 0 else OrderStatus.ACKNOWLEDGED
    return OrderStatus.UNKNOWN


class AngelOneAdapter(RestBrokerAdapter):
    name = "angelone"
    capabilities = frozenset(
        {
            Capability.EQUITY,
            Capability.ETF,
            Capability.FUTURES,
            Capability.OPTIONS,
            Capability.SHORTING,
        }
    )
    paper = False  # no sandbox: PaperBroker is Angel One's PAPER mode
    max_ref_length = 20  # conservative (UNVERIFIED): like Kite's tag

    def __init__(
        self,
        api_key: str,
        jwt_token: Secret,
        *,
        client_code: str,
        local_ip: str,
        public_ip: str,
        mac_address: str,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Clock | None = None,
        limiter: RateLimiter | None = None,
        poll_seconds: float = 2.0,
        guard_duplicates: bool = True,
        master_url: str = SCRIP_MASTER_URL,
        exchanges: Sequence[str] = ("NSE", "NFO", "BSE"),
    ) -> None:
        super().__init__(clock=clock, poll_seconds=poll_seconds, guard_duplicates=guard_duplicates)
        self._api_key, self._jwt, self.client_code = api_key, jwt_token, client_code
        self._ips = (local_ip, public_ip, mac_address)
        self._master_url = master_url
        self._exchanges = frozenset(exchanges)
        self._token_index: dict[str, InstrumentSpec] = {}
        shared = limiter or RateLimiter(
            {"default": RateSpec(Decimal("2"), 4), "orders": RateSpec(Decimal("5"), 5)}
        )
        self._rest = RestClient(
            BASE_URL, headers=self._headers, limiter=shared, error_mapper=None, transport=transport
        )
        self._http = httpx.AsyncClient(transport=transport, timeout=60)

    def _headers(self) -> dict[str, str]:
        local, public, mac = self._ips
        return {
            "Authorization": f"Bearer {self._jwt.reveal()}",
            "X-PrivateKey": self._api_key,
            "X-UserType": "USER",
            "X-SourceID": "WEB",
            "X-ClientLocalIP": local,
            "X-ClientPublicIP": public,
            "X-MACAddress": mac,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    @property
    def session_expires_at(self) -> datetime:
        return jwt_expiry(self._jwt.reveal()) or next_daily_expiry(self._clock.now(), time(5, 0))

    async def aclose(self) -> None:
        self._connected = False
        await self._rest.aclose()
        await self._http.aclose()

    # ------------------------------------------------------------------ envelope handling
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
        """One request; unwraps ``data`` and raises the taxonomy for ``status: false`` answers."""
        res = await self._rest.request(
            method, path, json_body=body, params=params, endpoint=endpoint, mutating=mutating
        )
        if not isinstance(res, dict):
            raise (
                AmbiguousError("SmartAPI returned a non-JSON answer")
                if mutating
                else TransientError("SmartAPI returned a non-JSON answer")
            )
        if res.get("status") in (True, "true", "True") or res.get("success") is True:
            return res.get("data")
        code, message = str(res.get("errorcode") or ""), str(res.get("message") or "request failed")
        if (
            code in _AUTH_CODES
            or "invalid token" in message.lower()
            or "session expired" in message.lower()
        ):
            raise AuthError(f"SmartAPI rejected the session: {message} ({code})")
        if "access rate" in message.lower() or "too many" in message.lower():
            raise RateLimitError(message, timedelta(seconds=1))
        if mutating and not code:
            raise AmbiguousError(
                f"SmartAPI said '{message}' without an error code: the order may exist"
            )
        raise OrderRejectedError(message, code or "REJECTED")

    # ------------------------------------------------------------------ hooks
    async def _login(self) -> None:
        if self._clock.now() >= self.session_expires_at:
            raise AuthError(
                "the Angel One JWT has expired: log in again (client code + password + TOTP)"
            )
        await self._call("GET", f"{_P}/user/v1/getProfile")

    async def _ping(self) -> HealthStatus:
        await self._call("GET", f"{_P}/user/v1/getProfile")
        return HealthStatus(
            ok=True,
            detail="SmartAPI session valid",
            checked_at=self._clock.now(),
            session_expires_at=self.session_expires_at,
        )

    async def _account(self) -> AccountSummary:
        d = await self._call("GET", f"{_P}/user/v1/getRMS")
        net, cash = to_decimal(d["net"]), to_decimal(d.get("availablecash") or d["net"])
        used = to_decimal(d.get("utilisedamount") or 0)
        return AccountSummary(
            account_id=self.client_code,
            broker=self.name,
            equity=Money(amount=net, currency="INR"),
            cash=Money(amount=cash, currency="INR"),
            margin_used=Money(amount=used, currency="INR"),
            margin_available=Money(amount=max(ZERO, cash), currency="INR"),
            as_of=self._clock.now(),
        )

    def _spec_for(self, exchange: str, token: str) -> InstrumentSpec | None:
        return self._token_index.get(f"{exchange}|{token}")

    async def _positions(self) -> list[Position]:
        out: list[Position] = []
        for r in (await self._call("GET", f"{_P}/order/v1/getPosition")) or []:
            qty = to_decimal(r["netqty"])
            if qty == 0:
                continue
            spec = self._spec_for(str(r["exchange"]), str(r["symboltoken"]))
            if spec is None:
                raise AdapterError(
                    f"position in {r.get('tradingsymbol')} is not in the instrument master; refresh it"
                )
            out.append(
                Position(
                    instrument=spec.instrument,
                    quantity=qty,
                    avg_price=to_decimal(r.get("avgnetprice") or r.get("totalbuyavgprice") or 0),
                    mark_price=to_decimal(r["ltp"]) if r.get("ltp") else None,
                    product=_PRODUCT_BACK.get(str(r.get("producttype")), ProductType.CNC),
                    broker=self.name,
                    account_id=self.client_code,
                    updated_at=self._clock.now(),
                )
            )
        return out

    def _to_order(self, r: dict[str, Any]) -> BrokerOrder:
        qty = to_decimal(r["quantity"])
        filled = to_decimal(r.get("filledshares") or 0)
        spec = self._spec_for(str(r["exchange"]), str(r["symboltoken"]))
        tag = r.get("ordertag")
        otype = _TYPE_BACK.get(str(r.get("ordertype")), OrderType.LIMIT)
        price = to_decimal(r["price"]) if r.get("price") not in (None, "", 0, "0", "0.0") else None
        trig = (
            to_decimal(r["triggerprice"])
            if r.get("triggerprice") not in (None, "", 0, "0", "0.0")
            else None
        )
        raw = str(r.get("orderstatus") or r.get("status") or "")
        return BrokerOrder(
            client_order_id=str(tag) if tag else None,
            client_ref=str(tag) if tag else None,
            broker_order_id=str(r["orderid"]),
            status=status_for(raw, filled),
            instrument_key=spec.key if spec else f"UNKNOWN:{r.get('tradingsymbol')}",
            side=Side.BUY if str(r["transactiontype"]).upper() == "BUY" else Side.SELL,
            order_type=otype,
            quantity=qty,
            filled_quantity=min(filled, qty),
            avg_fill_price=to_decimal(r["averageprice"])
            if filled > 0 and r.get("averageprice")
            else None,
            limit_price=price if otype in (OrderType.LIMIT, OrderType.STOP_LIMIT) else None,
            stop_price=trig,
            time_in_force=TimeInForce.IOC if r.get("duration") == "IOC" else TimeInForce.DAY,
            reject_reason=str(r["text"]) if raw.lower() == "rejected" and r.get("text") else None,
            updated_at=parse_broker_time(r["updatetime"], self._clock.now())
            if r.get("updatetime")
            else self._clock.now(),
            raw_status=raw,
        )

    async def _book(self) -> list[dict[str, Any]]:
        return (await self._call("GET", f"{_P}/order/v1/getOrderBook")) or []

    async def _open_orders(self) -> list[BrokerOrder]:
        live = {OrderStatus.SUBMITTING, OrderStatus.ACKNOWLEDGED, OrderStatus.PARTIALLY_FILLED}
        return [o for o in (self._to_order(r) for r in await self._book()) if o.status in live]

    async def _order_by_ref(self, ref: str) -> BrokerOrder | None:
        for r in await self._book():
            if str(r.get("ordertag") or "") == ref:
                return self._to_order(r)
        return None

    def _validate(self, req: OrderRequest) -> None:
        if (
            req.order_type not in _TYPE
            or req.time_in_force not in _DURATION
            or req.product not in _PRODUCT
        ):
            raise OrderRejectedError(
                "order shape not mapped for Angel One (types, DAY/IOC, CNC/MIS/NRML)", "UNSUPPORTED"
            )
        if self._specs.get(req.instrument.key) is None:
            raise OrderRejectedError(
                f"{req.instrument.key} is not in the instrument master", "UNKNOWN"
            )

    @staticmethod
    def _trading_symbol(spec: InstrumentSpec) -> str:
        """The master's symbol: cash equities carry an ``-EQ`` series suffix we strip from the neutral symbol."""
        sym = spec.instrument.symbol
        return f"{sym}-EQ" if spec.instrument.asset_class is AssetClass.EQUITY else sym

    @staticmethod
    def _venue(spec: InstrumentSpec) -> tuple[str, str]:
        exch, token = spec.tokens["angelone"].split("|", 1)
        return exch, token

    async def _place(self, req: OrderRequest, ref: str) -> OrderAck:
        spec = self._specs[req.instrument.key]
        exchange, token = self._venue(spec)
        stop = req.order_type in (OrderType.STOP, OrderType.STOP_LIMIT)
        body = {
            "variety": "STOPLOSS" if stop else "NORMAL",
            "tradingsymbol": self._trading_symbol(spec),
            "symboltoken": token,
            "transactiontype": req.side.value,
            "exchange": exchange,
            "ordertype": _TYPE[req.order_type],
            "producttype": _PRODUCT[req.product],
            "duration": _DURATION[req.time_in_force],
            "price": format(req.limit_price, "f") if req.limit_price is not None else "0",
            "triggerprice": format(req.stop_price, "f") if req.stop_price is not None else "0",
            "squareoff": "0",
            "stoploss": "0",
            "quantity": str(int(req.quantity)),
            "ordertag": ref,
        }
        data = await self._call(
            "POST", f"{_P}/order/v1/placeOrder", body=body, endpoint="orders", mutating=True
        )
        return OrderAck(
            client_order_id=req.client_order_id,
            broker_order_id=str(data["orderid"]),
            status=OrderStatus.ACKNOWLEDGED,
            received_at=self._clock.now(),
        )

    async def _modify(self, broker_order_id: str, changes: OrderChanges) -> OrderAck:
        current = next(
            (r for r in await self._book() if str(r["orderid"]) == broker_order_id), None
        )
        if current is None:
            raise OrderRejectedError("order not found", "404")
        body = {
            "variety": current.get("variety", "NORMAL"),
            "orderid": broker_order_id,
            "ordertype": current["ordertype"],
            "producttype": current["producttype"],
            "duration": current.get("duration", "DAY"),
            "price": format(changes.limit_price, "f")
            if changes.limit_price is not None
            else str(current.get("price", "0")),
            "triggerprice": format(changes.stop_price, "f")
            if changes.stop_price is not None
            else str(current.get("triggerprice", "0")),
            "quantity": str(int(changes.quantity))
            if changes.quantity is not None
            else str(current["quantity"]),
            "tradingsymbol": current["tradingsymbol"],
            "symboltoken": current["symboltoken"],
            "exchange": current["exchange"],
        }
        data = await self._call(
            "POST", f"{_P}/order/v1/modifyOrder", body=body, endpoint="orders", mutating=True
        )
        return OrderAck(
            client_order_id="",
            broker_order_id=str((data or {}).get("orderid", broker_order_id)),
            status=OrderStatus.ACKNOWLEDGED,
            received_at=self._clock.now(),
        )

    async def _cancel(self, broker_order_id: str) -> None:
        current = next(
            (r for r in await self._book() if str(r["orderid"]) == broker_order_id), None
        )
        variety = current.get("variety", "NORMAL") if current else "NORMAL"
        await self._call(
            "POST",
            f"{_P}/order/v1/cancelOrder",
            body={"variety": variety, "orderid": broker_order_id},
            endpoint="orders",
            mutating=True,
        )

    async def _fills(self, since: datetime) -> list[Fill]:
        book = {str(r["orderid"]): r for r in await self._book()}
        out: list[Fill] = []
        for t in (await self._call("GET", f"{_P}/order/v1/getTradeBook")) or []:
            when = (
                parse_broker_time(t["filltime"], self._clock.now())
                if t.get("filltime")
                else self._clock.now()
            )
            spec = self._spec_for(str(t["exchange"]), str(t.get("symboltoken", "")))
            if spec is None or when < since:
                continue
            order = book.get(str(t["orderid"]))
            out.append(
                Fill(
                    fill_id=str(t["fillid"]),
                    broker=self.name,
                    client_order_id=str(order["ordertag"])
                    if order and order.get("ordertag")
                    else None,
                    broker_order_id=str(t["orderid"]),
                    instrument_key=spec.key,
                    side=Side.BUY if str(t["transactiontype"]).upper() == "BUY" else Side.SELL,
                    quantity=to_decimal(t["fillsize"]),
                    price=to_decimal(t["fillprice"]),
                    exchange_ts=when,
                    receive_ts=self._clock.now(),
                )
            )
        return out

    async def _quotes(self, instruments: Sequence[Instrument]) -> list[Quote]:
        tokens: dict[str, list[str]] = {}
        for i in instruments:
            spec = self._specs.get(i.key)
            if spec:
                exch, tok = self._venue(spec)
                tokens.setdefault(exch, []).append(tok)
        data = await self._call(
            "POST", f"{_P}/market/v1/quote/", body={"mode": "FULL", "exchangeTokens": tokens}
        )
        now, out = self._clock.now(), []
        for row in (data or {}).get("fetched", []):
            spec = self._spec_for(str(row["exchange"]), str(row["symbolToken"]))
            if spec is None:
                continue
            depth = row.get("depth") or {}
            bid, ask = (depth.get("buy") or [{}])[0], (depth.get("sell") or [{}])[0]
            out.append(
                Quote(
                    instrument_key=spec.key,
                    bid=to_decimal(bid["price"]) if bid.get("price") else None,
                    ask=to_decimal(ask["price"]) if ask.get("price") else None,
                    last=to_decimal(row["ltp"]) if row.get("ltp") is not None else None,
                    bid_size=to_decimal(bid["quantity"])
                    if bid.get("quantity") is not None
                    else None,
                    ask_size=to_decimal(ask["quantity"])
                    if ask.get("quantity") is not None
                    else None,
                    exchange_ts=parse_broker_time(row["exchFeedTime"], now)
                    if row.get("exchFeedTime")
                    else now,
                    receive_ts=now,
                )
            )
        return out

    async def _bars(
        self, inst: Instrument, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        interval = {
            Timeframe.M1: "ONE_MINUTE",
            Timeframe.M5: "FIVE_MINUTE",
            Timeframe.M15: "FIFTEEN_MINUTE",
            Timeframe.M30: "THIRTY_MINUTE",
            Timeframe.H1: "ONE_HOUR",
            Timeframe.D1: "ONE_DAY",
        }.get(tf)
        if interval is None:
            raise AdapterError(
                f"Angel One history offers 1/5/15/30-minute, hourly and daily bars, not {tf.value}"
            )
        exch, tok = self._venue(self._specs[inst.key])
        fmt = "%Y-%m-%d %H:%M"
        data = await self._call(
            "POST",
            f"{_P}/historical/v1/getCandleData",
            body={
                "exchange": exch,
                "symboltoken": tok,
                "interval": interval,
                "fromdate": start.strftime(fmt),
                "todate": end.strftime(fmt),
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
            for c in (data or [])
        ]

    async def _master(self) -> list[InstrumentSpec]:
        try:
            response = await self._http.get(self._master_url)
        except httpx.TransportError as exc:
            raise TransientError(f"scrip master: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise TransientError(f"scrip master: HTTP {response.status_code}")
        today, specs = self._clock.now().date(), []
        for row in parse_json(response.text):
            spec = self._spec_from_row(row, today)
            if spec is not None:
                specs.append(spec)
        self._token_index = {s.tokens["angelone"]: s for s in specs}
        return specs

    def _spec_from_row(self, row: dict[str, Any], today: date) -> InstrumentSpec | None:
        exch, itype = (
            str(row.get("exch_seg", "")),
            _INSTRUMENT_TYPES.get(str(row.get("instrumenttype", ""))),
        )
        if exch not in self._exchanges or itype is None:
            return None
        symbol = str(row.get("symbol", ""))
        if exch in ("NSE", "BSE") and (not symbol.endswith("-EQ") or itype != "EQ"):
            return None  # cash market: equity series only
        expiry = (
            datetime.strptime(str(row["expiry"]), "%d%b%Y").replace(tzinfo=UTC).date()
            if row.get("expiry")
            else None
        )
        kind = itype
        if itype == "OPT":
            kind = "CE" if symbol.endswith("CE") else "PE"
        strike = (
            Decimal(str(row["strike"])) / 100
            if row.get("strike") not in (None, "", "-1.000000")
            else None
        )
        return make_spec(
            broker=self.name,
            exchange=exch,
            itype=kind,
            symbol=symbol.removesuffix("-EQ"),
            as_of=today,
            native_key="angelone",
            native_id=f"{exch}|{row['token']}",
            name=row.get("name"),
            underlying=row.get("name"),
            lot=row.get("lotsize") or 1,
            tick=(Decimal(str(row["tick_size"])) / 100) if row.get("tick_size") else None,
            expiry=expiry,
            strike=strike,
        )
