"""Zerodha Kite Connect adapter (India: NSE, BSE, MCX; cash, F&O, commodities, currency).

Verified against the official docs on 2026-10-01 (see ``docs/brokers/zerodha.md``).  Key points:

* Orders are form-encoded ``POST /orders/regular``; ``tag`` (<= 20 alphanumeric chars) carries our
  ``client_ref`` so ``order_status`` can find an order after a timeout.
* Market and SL-M orders require ``market_protection`` (``-1`` = automatic); ``0`` is rejected.
* SEBI retail-algo framework: orders from an IP that is not whitelisted on developers.kite.trade are
  rejected; the exchange algo id is attached by the broker; >10 orders/second needs exchange
  registration.  We cap ourselves below that (token bucket).
* The access token dies at 06:00 IST: we track it, raise ``AuthError`` (blocking orders) when it has
  expired, and report the expiry in ``health()`` so the dashboard can warn early.
* Quotes and fills are polled (REST).  Streaming via KiteTicker (binary websocket) is a TODO.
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
from bot.brokers.ratelimit import RateLimiter, RateSpec
from bot.brokers.zerodha import mapping
from bot.brokers.zerodha.session import IST, checksum, login_url, parse_kite_time, token_expiry
from bot.core.clock import Clock, SystemClock
from bot.core.decimals import to_decimal
from bot.core.enums import Capability, OrderStatus, OrderType, ProductType, Side, Timeframe
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.market import Bar, Quote
from bot.core.money import Money
from bot.core.orders import AccountSummary, Fill, OrderAck, OrderRequest, Position
from bot.core.secrets import Secret

__all__ = ["KiteAdapter"]

BASE_URL = "https://api.kite.trade"
_OPEN_STATUSES = {
    OrderStatus.SUBMITTING,
    OrderStatus.ACKNOWLEDGED,
    OrderStatus.PARTIALLY_FILLED,
    OrderStatus.UNKNOWN,
}
_INTERVALS = {
    Timeframe.M1: "minute",
    Timeframe.M5: "5minute",
    Timeframe.M15: "15minute",
    Timeframe.M30: "30minute",
    Timeframe.H1: "60minute",
    Timeframe.D1: "day",
}
# Below the documented ceilings (10 orders/s and 400/min; quotes 1/s; historical 3/s; others 10/s).
_RATES = {
    "orders": RateSpec(Decimal(6), 8),
    "quote": RateSpec(Decimal("0.9"), 1),
    "historical": RateSpec(Decimal("2.5"), 2),
    "default": RateSpec(Decimal(8), 8),
}
_EARLY_WARNING = timedelta(minutes=30)


class KiteAdapter:
    name = "zerodha"
    capabilities = frozenset(
        {
            Capability.EQUITY,
            Capability.ETF,
            Capability.OPTIONS,
            Capability.FUTURES,
            Capability.SHORTING,
        }
    )

    def __init__(
        self,
        api_key: str,
        *,
        access_token: Secret | None = None,
        token_issued_at: datetime | None = None,
        base_url: str = BASE_URL,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Clock | None = None,
        market_protection: str = "-1",  # automatic
        currency_underlyings: frozenset[str] = frozenset({"USDINR", "EURINR", "GBPINR", "JPYINR"}),
        poll_interval: timedelta = timedelta(seconds=1),
        limiter: RateLimiter | None = None,
        guard_duplicates: bool = True,
    ) -> None:
        self._guard_duplicates = guard_duplicates
        self._api_key = api_key
        self._token = access_token
        self._clock: Clock = clock or SystemClock()
        self._expires_at = token_expiry(token_issued_at) if token_issued_at else None
        self._market_protection = market_protection
        self._currency_underlyings = currency_underlyings
        self._poll = poll_interval
        self._connected = False
        self._specs: dict[str, InstrumentSpec] = {}
        self._by_token: dict[str, InstrumentSpec] = {}
        self._seen_trades: set[str] = set()
        self._rest = RestClient(
            base_url,
            headers=self._headers,
            limiter=limiter or RateLimiter(_RATES),
            error_mapper=_map_error,
            transport=transport,
        )

    # ------------------------------------------------------------------ login (customer-driven)
    def login_url(self) -> str:
        """Send the customer here; Zerodha redirects back with a one-time ``request_token``."""
        return login_url(self._api_key)

    async def complete_login(self, request_token: str, api_secret: Secret) -> datetime:
        """Exchange the ``request_token`` for an access token.  Returns when it expires (UTC)."""
        body = await self._rest.request(
            "POST",
            "/session/token",
            endpoint="default",
            mutating=False,
            data={
                "api_key": self._api_key,
                "request_token": request_token,
                "checksum": checksum(self._api_key, request_token, api_secret.reveal()),
            },
        )
        self._token = Secret(str(body["data"]["access_token"]))
        self._expires_at = token_expiry(self._clock.now())
        return self._expires_at

    @property
    def session_expires_at(self) -> datetime | None:
        return self._expires_at

    def _headers(self) -> dict[str, str]:
        headers = {"X-Kite-Version": "3"}
        if self._token is not None:
            headers["Authorization"] = f"token {self._api_key}:{self._token.reveal()}"
        return headers

    def _check_token(self) -> None:
        if self._token is None:
            raise AuthError("no Zerodha access token: the customer must log in (see login_url())")
        if self._expires_at is not None and self._clock.now() >= self._expires_at:
            raise AuthError(
                f"Zerodha session expired at {self._expires_at.isoformat()}; log in again"
            )

    def _require_session(self, *, for_orders: bool = True) -> None:
        """Token valid *and* adapter connected (``for_orders`` kept for call-site clarity)."""
        self._check_token()
        if not self._connected:
            raise TransientError("zerodha adapter is not connected")

    def client_ref(self, client_order_id: str) -> str:
        return mapping.client_ref(client_order_id)

    # ------------------------------------------------------------------ connection / health
    async def connect(self) -> None:
        self._check_token()
        await self._rest.request("GET", "/user/profile")
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False

    async def aclose(self) -> None:
        self._connected = False
        await self._rest.aclose()

    async def health(self) -> HealthStatus:
        now = self._clock.now()
        try:
            self._check_token()
            started = asyncio.get_running_loop().time()
            await self._rest.request("GET", "/user/profile")
            latency = Decimal(round((asyncio.get_running_loop().time() - started) * 1000))
        except AdapterError as exc:
            return HealthStatus(
                ok=False, detail=str(exc), checked_at=now, session_expires_at=self._expires_at
            )
        soon = self._expires_at is not None and self._expires_at - now < _EARLY_WARNING
        detail = (
            "connected"
            if not soon
            else f"connected; session expires {self._expires_at}: log in again soon"
        )
        return HealthStatus(
            ok=self._connected,
            detail=detail,
            checked_at=now,
            latency_ms=latency,
            session_expires_at=self._expires_at,
        )

    # ------------------------------------------------------------------ account
    async def account_summary(self) -> AccountSummary:
        """Equity is **approximated** as net balance + margin in use + holdings value + unrealised
        P&L: Kite has no single "net liquidation" field (verify against the Kite console)."""
        self._require_session(for_orders=False)
        margins = (await self._rest.request("GET", "/user/margins"))["data"]
        net = debits = unrealised = Decimal(0)
        for segment in ("equity", "commodity"):
            seg = margins.get(segment)
            if seg and seg.get("enabled", True):
                net += to_decimal(seg["net"])
                used = seg.get("utilised", {})
                debits += to_decimal(used.get("debits", 0))
                unrealised += to_decimal(used.get("m2m_unrealised", 0))
        holdings = await self._rest.request("GET", "/portfolio/holdings")
        holdings_value = sum(
            (
                to_decimal(h["quantity"] + h.get("t1_quantity", 0)) * to_decimal(h["last_price"])
                for h in holdings["data"]
            ),
            Decimal(0),
        )
        equity = net + debits + holdings_value + unrealised
        ccy = "INR"
        return AccountSummary(
            account_id=str(margins.get("user_id", "zerodha")),
            broker=self.name,
            equity=Money(amount=equity, currency=ccy),
            cash=Money(amount=net, currency=ccy),
            margin_used=Money(amount=debits, currency=ccy),
            margin_available=Money(amount=max(Decimal(0), net), currency=ccy),
            as_of=self._clock.now(),
        )

    async def positions(self) -> list[Position]:
        self._require_session(for_orders=False)
        await self._ensure_master()
        body = await self._rest.request("GET", "/portfolio/positions")
        out: list[Position] = []
        for row in body["data"]["net"]:
            qty = to_decimal(row["quantity"])
            if qty == 0:
                continue
            out.append(self._position(row, qty, ProductType(str(row["product"]))))
        holdings = await self._rest.request("GET", "/portfolio/holdings")
        for row in holdings["data"]:
            qty = to_decimal(row["quantity"]) + to_decimal(row.get("t1_quantity") or 0)
            if qty != 0:
                out.append(self._position(row, qty, ProductType.CNC))
        return out

    def _position(self, row: dict[str, Any], qty: Decimal, product: ProductType) -> Position:
        key = f"{mapping._REVERSE_MIC.get(row['exchange'], row['exchange'])}:{row['tradingsymbol']}"
        spec = self._specs.get(key)
        if spec is None:  # never guess an instrument's identity
            raise AdapterError(f"position in {key} is not in the instrument master; refresh it")
        last = to_decimal(row["last_price"]) if row.get("last_price") is not None else None
        return Position(
            instrument=spec.instrument,
            quantity=qty,
            avg_price=to_decimal(row["average_price"]),
            mark_price=last,
            product=product,
            broker=self.name,
            account_id="zerodha",
            updated_at=self._clock.now(),
        )

    # ------------------------------------------------------------------ orders
    async def place_order(self, req: OrderRequest) -> OrderAck:
        self._require_session(for_orders=True)
        fields = self._order_fields(req)
        # Kite does not de-duplicate tags: refuse to create a second order with the same tag.
        if self._guard_duplicates and await self.order_status(req.client_order_id) is not None:
            raise OrderRejectedError(
                f"order {req.client_order_id} already exists today", "DUPLICATE"
            )
        body = await self._rest.request(
            "POST", "/orders/regular", data=fields, endpoint="orders", mutating=True
        )
        data = body["data"]
        order_id = data["order_id"] if isinstance(data, dict) else data[0]["order_id"]
        return OrderAck(
            client_order_id=req.client_order_id,
            broker_order_id=str(order_id),
            status=OrderStatus.ACKNOWLEDGED,
            received_at=self._clock.now(),
        )

    def _order_fields(self, req: OrderRequest) -> dict[str, str]:
        exchange = mapping.exchange_for(req.instrument, self._currency_underlyings)
        order_type = mapping.order_type_for(req.order_type)
        fields = {
            "exchange": exchange,
            "tradingsymbol": req.instrument.symbol,
            "transaction_type": req.side.value,
            "order_type": order_type,
            "quantity": format(req.quantity.to_integral_value(), "f"),
            "product": mapping.product_for(req.product),
            "validity": mapping.tif_for(req.time_in_force),
            "tag": mapping.client_ref(req.client_order_id),
        }
        if req.quantity != req.quantity.to_integral_value():
            raise OrderRejectedError("Kite quantities are whole numbers", "FRACTIONAL")
        if req.limit_price is not None:
            fields["price"] = format(req.limit_price, "f")
        if req.stop_price is not None:
            fields["trigger_price"] = format(req.stop_price, "f")
        if req.order_type in (OrderType.MARKET, OrderType.STOP):
            fields["market_protection"] = self._market_protection  # mandatory for API market orders
        return fields

    async def modify_order(self, broker_order_id: str, changes: OrderChanges) -> OrderAck:
        self._require_session(for_orders=True)
        fields: dict[str, str] = {}
        if changes.quantity is not None:
            fields["quantity"] = format(changes.quantity.to_integral_value(), "f")
        if changes.limit_price is not None:
            fields["price"] = format(changes.limit_price, "f")
        if changes.stop_price is not None:
            fields["trigger_price"] = format(changes.stop_price, "f")
        if changes.order_type is not None:
            fields["order_type"] = mapping.order_type_for(changes.order_type)
        if changes.time_in_force is not None:
            fields["validity"] = mapping.tif_for(changes.time_in_force)
        if not fields:
            raise OrderRejectedError("nothing to modify", "EMPTY")
        body = await self._rest.request(
            "PUT",
            f"/orders/regular/{broker_order_id}",
            data=fields,
            endpoint="orders",
            mutating=True,
        )
        return OrderAck(
            client_order_id="",
            broker_order_id=str(body["data"]["order_id"]),
            status=OrderStatus.ACKNOWLEDGED,
            received_at=self._clock.now(),
        )

    async def cancel_order(self, broker_order_id: str) -> None:
        self._require_session(for_orders=True)
        await self._rest.request(
            "DELETE", f"/orders/regular/{broker_order_id}", endpoint="orders", mutating=True
        )

    async def _orders(self) -> list[BrokerOrder]:
        self._require_session(for_orders=False)
        body = await self._rest.request("GET", "/orders")
        return [mapping.to_broker_order(row) for row in body["data"]]

    async def open_orders(self) -> list[BrokerOrder]:
        return [o for o in await self._orders() if o.status in _OPEN_STATUSES]

    async def order_status(self, client_order_id: str) -> BrokerOrder | None:
        """Find today's order carrying our tag (a previous day's orders are not listed)."""
        ref = self.client_ref(client_order_id)
        matches = [o for o in await self._orders() if o.client_ref == ref]
        if not matches:
            return None
        return max(matches, key=lambda o: o.updated_at)

    # ------------------------------------------------------------------ fills / quotes (polling)
    async def executions_since(self, since: datetime) -> list[Fill]:
        """Today's trades at/after ``since`` (recovers fills missed while disconnected)."""
        self._require_session(for_orders=False)
        body = await self._rest.request("GET", "/trades")
        return [f for f in (self._fill(t) for t in body["data"]) if f.exchange_ts >= since]

    def _fill(self, row: dict[str, Any]) -> Fill:
        exchange = str(row["exchange"])
        ts = parse_kite_time(str(row.get("exchange_timestamp") or row["fill_timestamp"]))
        return Fill(
            fill_id=str(row["trade_id"]),
            broker=self.name,
            broker_order_id=str(row["order_id"]),
            instrument_key=f"{mapping._REVERSE_MIC.get(exchange, exchange)}:{row['tradingsymbol']}",
            side=Side(str(row["transaction_type"]).upper()),
            quantity=to_decimal(row["quantity"]),
            price=to_decimal(row["average_price"]),
            exchange_ts=ts,
            receive_ts=self._clock.now(),
        )

    async def stream_fills(self) -> AsyncIterator[Fill]:
        while self._connected:
            for fill in await self.executions_since(datetime(1970, 1, 1, tzinfo=UTC)):
                if fill.fill_id not in self._seen_trades:
                    self._seen_trades.add(fill.fill_id)
                    yield fill
            await asyncio.sleep(self._poll.total_seconds())

    async def stream_quotes(self, instruments: list[Instrument]) -> AsyncIterator[Quote]:
        keys = [
            f"{mapping.exchange_for(i, self._currency_underlyings)}:{i.symbol}" for i in instruments
        ]
        while self._connected:
            body = await self._rest.request("GET", "/quote", params={"i": keys}, endpoint="quote")
            now = self._clock.now()
            for name, q in body["data"].items():
                depth = q.get("depth") or {}
                bid = (depth.get("buy") or [{}])[0].get("price")
                ask = (depth.get("sell") or [{}])[0].get("price")
                exchange, _, symbol = name.partition(":")
                stamp = parse_kite_time(str(q.get("timestamp") or q.get("last_trade_time")))
                yield Quote(
                    instrument_key=f"{mapping._REVERSE_MIC.get(exchange, exchange)}:{symbol}",
                    bid=to_decimal(bid) if bid else None,
                    ask=to_decimal(ask) if ask else None,
                    last=to_decimal(q["last_price"]) if q.get("last_price") is not None else None,
                    volume=to_decimal(q["volume"]) if q.get("volume") is not None else None,
                    exchange_ts=stamp,
                    receive_ts=now,
                )
            await asyncio.sleep(self._poll.total_seconds())

    # ------------------------------------------------------------------ history / master
    async def history(
        self, inst: Instrument, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        if tf not in _INTERVALS:
            raise NotSupportedError(f"Kite has no {tf.value} candles")
        await self._ensure_master()
        spec = self._specs.get(inst.key)
        if spec is None or not spec.tokens.get(mapping.BROKER):
            raise NotSupportedError(f"{inst.key} is not in the Zerodha instrument master")
        fmt = "%Y-%m-%d %H:%M:%S"
        ist = IST
        body = await self._rest.request(
            "GET",
            f"/instruments/historical/{spec.tokens[mapping.BROKER]}/{_INTERVALS[tf]}",
            params={
                "from": start.astimezone(ist).strftime(fmt),
                "to": end.astimezone(ist).strftime(fmt),
            },
            endpoint="historical",
        )
        now = self._clock.now()
        bars: list[Bar] = []
        for candle in body["data"]["candles"]:
            ts, o, h, lo, c, v = mapping.candle_bar_fields(candle)
            if start <= ts < end:
                bars.append(
                    Bar(
                        instrument_key=inst.key,
                        timeframe=tf,
                        open=o,
                        high=h,
                        low=lo,
                        close=c,
                        volume=v,
                        exchange_ts=ts,
                        receive_ts=now,
                    )
                )
        return bars

    async def _ensure_master(self) -> None:
        if not self._specs:
            await self.instrument_master()

    async def instrument_master(self) -> list[InstrumentSpec]:
        """Download today's instrument dump (lot/tick/expiry come from here, never from code)."""
        self._require_session(for_orders=False)
        text = await self._rest.request("GET", "/instruments", raw=True)
        specs = mapping.parse_instruments(text, self._clock.now().date())
        self._specs = {s.key: s for s in specs}
        self._by_token = {s.tokens[mapping.BROKER]: s for s in specs}
        return specs

    @staticmethod
    def static_ip_note() -> str:
        return (
            "Orders from an IP that is not whitelisted under 'IP Whitelist' on "
            "developers.kite.trade are rejected (SEBI retail algo framework). "
            "Run the bot from that static IP."
        )


def _map_error(status: int, body: Any, text: str) -> AdapterError | None:
    """Kite errors: ``{"status": "error", "message": "...", "error_type": "OrderException"}``."""
    if not isinstance(body, dict):
        return None
    kind, message = str(body.get("error_type", "")), str(body.get("message", text[:200]))
    if kind == "TokenException" or status == 403:
        return AuthError(f"Zerodha session invalid: {message}")
    if kind in (
        "InputException",
        "OrderException",
        "MarginException",
        "HoldingException",
        "UserException",
    ):
        return OrderRejectedError(message, kind)
    return None
