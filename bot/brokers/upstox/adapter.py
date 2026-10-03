"""Upstox adapter (India: NSE/BSE cash, NSE F&O).

Docs read 2026-10-02 (upstox.com/developer/api-documentation: place-order, get-order-details, rate-limiting).
Facts used:

* orders go to ``https://api-hft.upstox.com/v2/order/place`` (JSON body: ``quantity``, ``product`` I/D/MTF,
  ``validity`` DAY/IOC, ``price``, ``instrument_token``, ``order_type`` MARKET/LIMIT/SL/SL-M,
  ``transaction_type``, ``disclosed_quantity``, ``trigger_price``, ``tag``, ``market_protection``); the response
  is ``{"status": "success", "data": {"order_id": ...}}``; the order API runs 05:30-24:00 IST;
* ``GET /v2/order/details`` takes ``order_id`` **or ``tag``** (error UDAPI100059 asks for one of them); orders
  stay queryable for one trading day;
* regular (unregistered) algos: 10 orders/second, 500/minute, **2,000 per 30 minutes** (the binding limit,
  about 1.1/s sustained); standard APIs share the 2,000/30 min cap; exceeding limits may suspend access;
* the customer logs in (OAuth) and the access token lapses daily (03:30 IST; UNVERIFIED): no stored password.

UNVERIFIED (not shown by the pages we could read): the exact ``tag`` length limit, the status appendix beyond
``complete``/``open``/``rejected``/``cancelled`` and the interim ``... pending`` states, the ``tick_size`` unit in the
instrument file (treated as paise), the shapes of retrieve-all, trades-for-day, positions and funds responses, and
how the broker attaches the exchange algo id.  Confirm against a live account with small orders.
"""

from __future__ import annotations

import gzip
from collections.abc import Sequence
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any

import httpx

from bot.brokers.base import (
    AdapterError,
    AuthError,
    BrokerOrder,
    HealthStatus,
    OrderChanges,
    OrderRejectedError,
    TransientError,
)
from bot.brokers.http import RestClient
from bot.brokers.india import make_spec, next_daily_expiry, parse_ist
from bot.brokers.ratelimit import RateLimiter, RateSpec
from bot.brokers.restbase import RestBrokerAdapter
from bot.brokers.wire import wire_number
from bot.core.clock import Clock
from bot.core.dataio import parse_json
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

__all__ = ["UpstoxAdapter"]

API_URL, ORDER_URL, ASSET_URL = (
    "https://api.upstox.com",
    "https://api-hft.upstox.com",
    "https://assets.upstox.com",
)
_SEGMENTS = ("NSE_EQ", "BSE_EQ", "NSE_FO")
_TYPE = {
    OrderType.MARKET: "MARKET",
    OrderType.LIMIT: "LIMIT",
    OrderType.STOP: "SL-M",
    OrderType.STOP_LIMIT: "SL",
}
_TYPE_BACK = {
    "MARKET": OrderType.MARKET,
    "LIMIT": OrderType.LIMIT,
    "SL-M": OrderType.STOP,
    "SL": OrderType.STOP_LIMIT,
}
_PRODUCT = {ProductType.MIS: "I", ProductType.CNC: "D", ProductType.NRML: "D"}
_PRODUCT_BACK = {"I": ProductType.MIS, "D": ProductType.CNC}
_VALIDITY = {TimeInForce.DAY: "DAY", TimeInForce.IOC: "IOC"}
_WORKING = {
    "open",
    "trigger pending",
    "after market order req received",
    "modify pending",
    "modify validation pending",
    "cancel pending",
    "not modified",
    "not cancelled",
}
_INTERIM = {"put order req received", "validation pending", "open pending"}


def status_for(raw: str, filled: Decimal) -> OrderStatus:
    s = raw.strip().lower()
    if s == "complete":
        return OrderStatus.FILLED
    if s in ("cancelled", "cancelled after market order"):
        return OrderStatus.CANCELLED
    if s == "rejected":
        return OrderStatus.REJECTED
    if s in _INTERIM:
        return OrderStatus.SUBMITTING
    if s in _WORKING:
        return OrderStatus.PARTIALLY_FILLED if filled > 0 else OrderStatus.ACKNOWLEDGED
    return OrderStatus.UNKNOWN  # an unrecognised status forces a status query, never a guess


def _map_error(status: int, body: Any, text: str) -> AdapterError | None:
    message, code = text[:200], str(status)
    if isinstance(body, dict):
        errors = body.get("errors")
        if isinstance(errors, list) and errors:
            first = errors[0]
            message = str(first.get("message", message))
            code = str(first.get("errorCode", code))
    if status in (401, 403) or code in ("UDAPI100050", "UDAPI100011"):
        return AuthError(f"Upstox rejected the credentials/session: {message}")
    if status in (400, 404, 422):
        return OrderRejectedError(message, code if code != str(status) else str(status))
    return None


class UpstoxAdapter(RestBrokerAdapter):
    name = "upstox"
    capabilities = frozenset(
        {
            Capability.EQUITY,
            Capability.ETF,
            Capability.FUTURES,
            Capability.OPTIONS,
            Capability.SHORTING,
        }
    )
    paper = False  # no order sandbox is assumed: PaperBroker is Upstox's PAPER mode
    max_ref_length = 40

    def __init__(
        self,
        access_token: Secret,
        *,
        token_issued_at: datetime,
        transport: httpx.AsyncBaseTransport | None = None,
        asset_transport: httpx.AsyncBaseTransport | None = None,
        clock: Clock | None = None,
        limiter: RateLimiter | None = None,
        poll_seconds: float = 3.0,
        guard_duplicates: bool = True,
        segments: Sequence[str] = _SEGMENTS,
    ) -> None:
        super().__init__(clock=clock, poll_seconds=poll_seconds, guard_duplicates=guard_duplicates)
        self._token = access_token
        self.token_issued_at = token_issued_at
        self._segments = tuple(segments)
        shared = limiter or RateLimiter(
            {"default": RateSpec(Decimal("1.0"), 10), "orders": RateSpec(Decimal("1.0"), 8)}
        )

        def headers() -> dict[str, str]:
            return {
                "Authorization": f"Bearer {access_token.reveal()}",
                "Accept": "application/json",
            }

        self._api = RestClient(
            API_URL, headers=headers, limiter=shared, error_mapper=_map_error, transport=transport
        )
        self._orders = RestClient(
            ORDER_URL, headers=headers, limiter=shared, error_mapper=_map_error, transport=transport
        )
        self._assets = httpx.AsyncClient(
            base_url=ASSET_URL, transport=asset_transport or transport, timeout=60
        )

    @property
    def session_expires_at(self) -> datetime:
        return next_daily_expiry(self.token_issued_at, time(3, 30))

    async def aclose(self) -> None:
        self._connected = False
        await self._api.aclose()
        await self._orders.aclose()
        await self._assets.aclose()

    # ------------------------------------------------------------------ session
    async def _login(self) -> None:
        if self._clock.now() >= self.session_expires_at:
            raise AuthError("the Upstox access token has expired: log in again (it lapses daily)")
        await self._api.request("GET", "/v2/user/profile")

    async def _ping(self) -> HealthStatus:
        await self._api.request("GET", "/v2/user/profile")
        return HealthStatus(
            ok=True,
            detail="Upstox session valid",
            checked_at=self._clock.now(),
            session_expires_at=self.session_expires_at,
        )

    # ------------------------------------------------------------------ account
    async def _account(self) -> AccountSummary:
        data = (
            await self._api.request(
                "GET", "/v2/user/get-funds-and-margin", params={"segment": "SEC"}
            )
        )["data"]["equity"]
        available, used = (
            to_decimal(data["available_margin"]),
            to_decimal(data.get("used_margin") or 0),
        )
        return AccountSummary(
            account_id="upstox",
            broker=self.name,
            equity=Money(amount=available + used, currency="INR"),
            cash=Money(amount=to_decimal(data.get("notional_cash") or available), currency="INR"),
            margin_used=Money(amount=used, currency="INR"),
            margin_available=Money(amount=max(ZERO, available), currency="INR"),
            as_of=self._clock.now(),
        )

    def _spec_for_token(self, token: str) -> InstrumentSpec | None:
        return next((s for s in self._specs.values() if s.tokens.get("upstox") == token), None)

    async def _positions(self) -> list[Position]:
        rows = (await self._api.request("GET", "/v2/portfolio/short-term-positions"))["data"] or []
        out: list[Position] = []
        for r in rows:
            qty = to_decimal(r["quantity"])
            if qty == 0:
                continue
            spec = self._spec_for_token(str(r["instrument_token"]))
            if spec is None:
                raise AdapterError(
                    f"position in {r.get('trading_symbol')} is not in the instrument master; refresh it"
                )
            out.append(
                Position(
                    instrument=spec.instrument,
                    quantity=qty,
                    avg_price=to_decimal(r.get("average_price") or r.get("buy_price") or 0),
                    mark_price=to_decimal(r["last_price"]) if r.get("last_price") else None,
                    product=_PRODUCT_BACK.get(str(r.get("product")), ProductType.CNC),
                    broker=self.name,
                    account_id="upstox",
                    updated_at=self._clock.now(),
                )
            )
        return out

    # ------------------------------------------------------------------ orders
    def _to_order(self, r: dict[str, Any]) -> BrokerOrder:
        filled = to_decimal(r.get("filled_quantity") or 0)
        qty = to_decimal(r["quantity"])
        spec = self._spec_for_token(str(r.get("instrument_token")))
        tag = r.get("tag")
        otype = _TYPE_BACK.get(str(r.get("order_type")), OrderType.LIMIT)
        price = to_decimal(r["price"]) if r.get("price") not in (None, "", 0, "0") else None
        trigger = (
            to_decimal(r["trigger_price"])
            if r.get("trigger_price") not in (None, "", 0, "0")
            else None
        )
        return BrokerOrder(
            client_order_id=str(tag) if tag else None,
            client_ref=str(tag) if tag else None,
            broker_order_id=str(r["order_id"]),
            status=status_for(str(r["status"]), filled),
            instrument_key=spec.key if spec else f"UNKNOWN:{r.get('trading_symbol')}",
            side=Side.BUY if str(r["transaction_type"]).upper() == "BUY" else Side.SELL,
            order_type=otype,
            quantity=qty,
            filled_quantity=min(filled, qty),
            avg_fill_price=to_decimal(r["average_price"])
            if filled > 0 and r.get("average_price")
            else None,
            limit_price=price if otype in (OrderType.LIMIT, OrderType.STOP_LIMIT) else None,
            stop_price=trigger,
            time_in_force=TimeInForce.IOC if r.get("validity") == "IOC" else TimeInForce.DAY,
            reject_reason=str(r["status_message"])
            if str(r["status"]).lower() == "rejected" and r.get("status_message")
            else None,
            updated_at=parse_ist(r["exchange_timestamp"])
            if r.get("exchange_timestamp")
            else (
                parse_ist(r["order_timestamp"]) if r.get("order_timestamp") else self._clock.now()
            ),
            raw_status=str(r["status"]),
        )

    async def _all_orders(self) -> list[dict[str, Any]]:
        return (await self._api.request("GET", "/v2/order/retrieve-all"))["data"] or []

    async def _open_orders(self) -> list[BrokerOrder]:
        open_states = {
            OrderStatus.SUBMITTING,
            OrderStatus.ACKNOWLEDGED,
            OrderStatus.PARTIALLY_FILLED,
        }
        return [
            o
            for o in (self._to_order(r) for r in await self._all_orders())
            if o.status in open_states
        ]

    async def _order_by_ref(self, ref: str) -> BrokerOrder | None:
        for r in await self._all_orders():
            if str(r.get("tag") or "") == ref:
                return self._to_order(r)
        return None

    def _validate(self, req: OrderRequest) -> None:
        if req.order_type not in _TYPE:
            raise OrderRejectedError(f"Upstox has no {req.order_type.value} order", "UNSUPPORTED")
        if req.time_in_force not in _VALIDITY:
            raise OrderRejectedError(
                f"validity {req.time_in_force.value} is not mapped (DAY/IOC only)", "UNSUPPORTED"
            )
        if req.product not in _PRODUCT:
            raise OrderRejectedError(f"product {req.product.value} is not mapped", "UNSUPPORTED")
        if self._specs.get(req.instrument.key) is None:
            raise OrderRejectedError(
                f"{req.instrument.key} is not in the instrument master", "UNKNOWN"
            )

    async def _place(self, req: OrderRequest, ref: str) -> OrderAck:
        spec = self._specs[req.instrument.key]
        body: dict[str, Any] = {
            "quantity": int(req.quantity),
            "product": _PRODUCT[req.product],
            "validity": _VALIDITY[req.time_in_force],
            "price": wire_number(req.limit_price) if req.limit_price is not None else 0,
            "tag": ref,
            "instrument_token": spec.tokens["upstox"],
            "order_type": _TYPE[req.order_type],
            "transaction_type": req.side.value,
            "disclosed_quantity": 0,
            "trigger_price": wire_number(req.stop_price) if req.stop_price is not None else 0,
            "is_amo": False,
        }
        if req.order_type is OrderType.MARKET:
            body[
                "market_protection"
            ] = -1  # automatic protection (documented: required for market orders)
        res = await self._orders.request(
            "POST", "/v2/order/place", json_body=body, endpoint="orders", mutating=True
        )
        return OrderAck(
            client_order_id=req.client_order_id,
            broker_order_id=str(res["data"]["order_id"]),
            status=OrderStatus.ACKNOWLEDGED,
            received_at=self._clock.now(),
        )

    async def _modify(self, broker_order_id: str, changes: OrderChanges) -> OrderAck:
        current = next(
            (r for r in await self._all_orders() if str(r["order_id"]) == broker_order_id), None
        )
        if current is None:
            raise OrderRejectedError("order not found", "404")
        body: dict[str, Any] = {
            "order_id": broker_order_id,
            "validity": current.get("validity", "DAY"),
            "order_type": current["order_type"],
            "quantity": int(
                changes.quantity
                if changes.quantity is not None
                else to_decimal(current["quantity"])
            ),
            "price": wire_number(
                changes.limit_price
                if changes.limit_price is not None
                else to_decimal(current.get("price") or 0)
            ),
            "trigger_price": wire_number(
                changes.stop_price
                if changes.stop_price is not None
                else to_decimal(current.get("trigger_price") or 0)
            ),
            "disclosed_quantity": 0,
        }
        res = await self._api.request(
            "PUT", "/v2/order/modify", json_body=body, endpoint="orders", mutating=True
        )
        return OrderAck(
            client_order_id="",
            broker_order_id=str(res["data"]["order_id"]),
            status=OrderStatus.ACKNOWLEDGED,
            received_at=self._clock.now(),
        )

    async def _cancel(self, broker_order_id: str) -> None:
        await self._api.request(
            "DELETE",
            "/v2/order/cancel",
            params={"order_id": broker_order_id},
            endpoint="orders",
            mutating=True,
        )

    # ------------------------------------------------------------------ fills (real executions)
    async def _fills(self, since: datetime) -> list[Fill]:
        rows = (await self._api.request("GET", "/v2/order/trades/get-trades-for-day"))["data"] or []
        refs = {str(o["order_id"]): o for o in await self._all_orders()}
        out: list[Fill] = []
        for r in rows:
            when = (
                parse_ist(r["exchange_timestamp"])
                if r.get("exchange_timestamp")
                else self._clock.now()
            )
            spec = self._spec_for_token(str(r.get("instrument_token")))
            order = refs.get(str(r["order_id"]))
            if when < since or spec is None:
                continue
            out.append(
                Fill(
                    fill_id=str(r["trade_id"]),
                    broker=self.name,
                    client_order_id=(str(order["tag"]) if order and order.get("tag") else None),
                    broker_order_id=str(r["order_id"]),
                    instrument_key=spec.key,
                    side=Side.BUY if str(r["transaction_type"]).upper() == "BUY" else Side.SELL,
                    quantity=to_decimal(r["quantity"]),
                    price=to_decimal(r["average_price"]),
                    exchange_ts=when,
                    receive_ts=self._clock.now(),
                )
            )
        return out

    # ------------------------------------------------------------------ data
    async def _quotes(self, instruments: Sequence[Instrument]) -> list[Quote]:
        tokens = [self._specs[i.key].tokens["upstox"] for i in instruments if i.key in self._specs]
        data = (
            await self._api.request(
                "GET", "/v2/market-quote/quotes", params={"instrument_key": ",".join(tokens)}
            )
        )["data"]
        now, out = self._clock.now(), []
        for row in data.values():
            spec = self._spec_for_token(str(row.get("instrument_token")))
            if spec is None:
                continue
            depth = row.get("depth") or {}
            bid = (depth.get("buy") or [{}])[0]
            ask = (depth.get("sell") or [{}])[0]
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
                    exchange_ts=parse_ist(row["timestamp"]) if row.get("timestamp") else now,
                    receive_ts=now,
                )
            )
        return out

    async def _bars(
        self, inst: Instrument, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        interval = {
            Timeframe.M1: "1minute",
            Timeframe.M30: "30minute",
            Timeframe.D1: "day",
            Timeframe.W1: "week",
            Timeframe.MN1: "month",
        }.get(tf)
        if interval is None:
            raise AdapterError(
                f"Upstox history offers 1minute, 30minute, day, week and month bars, not {tf.value}"
            )
        spec = self._specs[inst.key]
        token = spec.tokens["upstox"]
        path = f"/v2/historical-candle/{token}/{interval}/{end.date().isoformat()}/{start.date().isoformat()}"
        candles = (await self._api.request("GET", path))["data"]["candles"]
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
            for c in candles
        ]

    async def _master(self) -> list[InstrumentSpec]:
        today = self._clock.now().date()
        specs: list[InstrumentSpec] = []
        for exchange in sorted({s.split("_")[0] for s in self._segments}):
            try:
                response = await self._assets.get(
                    f"/market-quote/instruments/exchange/{exchange}.json.gz"
                )
            except httpx.TransportError as exc:
                raise TransientError(
                    f"instrument file for {exchange}: {type(exc).__name__}"
                ) from exc
            if response.status_code != 200:
                raise TransientError(f"instrument file for {exchange}: HTTP {response.status_code}")
            for row in parse_json(gzip.decompress(response.content).decode()):
                spec = self._spec_from_row(row, today)
                if spec is not None:
                    specs.append(spec)
        return specs

    def _spec_from_row(self, row: dict[str, Any], today: date) -> InstrumentSpec | None:
        if row.get("segment") not in self._segments:
            return None
        itype = str(row.get("instrument_type", ""))
        expiry = (
            datetime.fromtimestamp(int(row["expiry"]) / 1000, UTC)
            .astimezone(parse_ist("2000-01-01 00:00:00").tzinfo)
            .date()
            if row.get("expiry")
            else None
        )
        tick = (
            Decimal(str(row["tick_size"])) / 100 if row.get("tick_size") else None
        )  # the file gives paise (UNVERIFIED)
        return make_spec(
            broker=self.name,
            exchange=str(row.get("exchange", "")),
            itype=itype,
            symbol=str(row.get("trading_symbol", "")),
            as_of=today,
            native_key="upstox",
            native_id=str(row["instrument_key"]),
            name=row.get("name"),
            underlying=row.get("underlying_symbol"),
            lot=row.get("lot_size", 1),
            tick=tick,
            expiry=expiry,
            strike=row.get("strike_price"),
            freeze=row.get("freeze_quantity"),
        )
