"""Alpaca adapter: US equities/ETFs and crypto, paper and live.

Docs read 2026-10-01 (docs.alpaca.markets).

* ``paper=True`` (default) talks to paper-api.alpaca.markets; live needs ``paper=False`` explicitly.
* ``client_order_id`` (up to 128 characters) carries our id in full.
* Replace (``PATCH /v2/orders/{id}``) creates a *new* order id; ``order_status`` follows the
  ``replaced_by`` chain so the original client id keeps resolving (UNVERIFIED against the live API:
  see docs/brokers/alpaca.md).
* Fills stream over the ``trade_updates`` websocket (binary-framed JSON); history comes from
  ``/v2/account/activities/FILL``.  Quotes/bars use the market-data API (free IEX feed by default:
  **not** the consolidated NBBO, so spreads look wider than they are).
* Options and crypto market data are TODO (capabilities reflect that).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol

import httpx
import websockets

from bot.brokers.alpaca import mapping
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
from bot.core.clock import Clock, SystemClock
from bot.core.decimals import to_decimal
from bot.core.enums import (
    AssetClass,
    Capability,
    OptionType,
    OrderStatus,
    OrderType,
    Side,
    Timeframe,
)
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.market import Bar, Quote
from bot.core.money import Money
from bot.core.options import OptionChain, OptionQuote
from bot.core.orders import AccountSummary, Fill, OrderAck, OrderRequest, Position
from bot.core.secrets import Secret

__all__ = ["AlpacaAdapter"]

PAPER_URL, LIVE_URL = "https://paper-api.alpaca.markets", "https://api.alpaca.markets"
DATA_URL = "https://data.alpaca.markets"
PAPER_WS, LIVE_WS = "wss://paper-api.alpaca.markets/stream", "wss://api.alpaca.markets/stream"
# Not stated in the pages we could read; Alpaca's commonly cited ceiling is 200 requests/minute.
_RATES = {"default": RateSpec(Decimal("2.5"), 5)}
_OPEN = {
    OrderStatus.SUBMITTING,
    OrderStatus.ACKNOWLEDGED,
    OrderStatus.PARTIALLY_FILLED,
    OrderStatus.UNKNOWN,
}
_CHAIN_LIMIT = 5
CRYPTO_SNAPSHOTS = "/v1beta3/crypto/us/snapshots"
CRYPTO_BARS = "/v1beta3/crypto/us/bars"


class WebSocketLike(Protocol):
    async def send(self, message: str) -> None: ...

    async def recv(self) -> str | bytes: ...

    async def close(self) -> None: ...


WsConnect = Callable[[str], Awaitable[WebSocketLike]]


async def _default_ws(url: str) -> WebSocketLike:
    return await websockets.connect(url)  # type: ignore[no-any-return]


class AlpacaAdapter:
    name = "alpaca"
    capabilities = frozenset(
        {
            Capability.EQUITY,
            Capability.ETF,
            Capability.CRYPTO,
            Capability.SHORTING,
            Capability.FRACTIONAL,
            Capability.TRAILING,
            Capability.PAPER,
        }
    )

    def __init__(
        self,
        key_id: str,
        secret: Secret,
        *,
        paper: bool = True,
        transport: httpx.AsyncBaseTransport | None = None,
        data_transport: httpx.AsyncBaseTransport | None = None,
        ws_connect: WsConnect | None = None,
        clock: Clock | None = None,
        feed: str = "iex",
        limiter: RateLimiter | None = None,
        guard_duplicates: bool = True,
        extended_hours: bool = False,
        option_feed: str = "indicative",
    ) -> None:
        self.paper = paper
        self._key_id, self._secret = key_id, secret
        self._clock: Clock = clock or SystemClock()
        self._feed = feed
        self._option_feed = option_feed  # "indicative" (free, delayed) or "opra"
        self._guard_duplicates = guard_duplicates
        self._extended_hours = extended_hours
        self._ws_url = PAPER_WS if paper else LIVE_WS
        self._ws_connect = ws_connect or _default_ws
        self._connected = False
        self._specs: dict[str, InstrumentSpec] = {}
        self._by_symbol: dict[str, str] = {}
        shared = limiter or RateLimiter(_RATES)
        self._rest = RestClient(
            PAPER_URL if paper else LIVE_URL,
            headers=self._headers,
            limiter=shared,
            error_mapper=_map_error,
            transport=transport,
        )
        self._data = RestClient(
            DATA_URL,
            headers=self._headers,
            limiter=shared,
            error_mapper=_map_error,
            transport=data_transport or transport,
        )

    def _headers(self) -> dict[str, str]:
        return {"APCA-API-KEY-ID": self._key_id, "APCA-API-SECRET-KEY": self._secret.reveal()}

    def _key(self, row: dict[str, Any]) -> str:
        """``EXCHANGE:SYMBOL`` for a row that may lack an exchange (orders, fills): resolved through
        the instrument master by symbol, falling back to what the row itself says."""
        symbol = str(row["symbol"])
        if symbol.endswith("USD") and "/" not in symbol:
            symbol = f"{symbol[:-3]}/USD"
        return self._by_symbol.get(symbol) or mapping.instrument_key(row)

    def client_ref(self, client_order_id: str) -> str:
        return client_order_id  # up to 128 characters are accepted

    def _require(self) -> None:
        if not self._connected:
            raise TransientError("alpaca adapter is not connected")

    # ------------------------------------------------------------------ connection / health
    async def connect(self) -> None:
        account = await self._rest.request("GET", "/v2/account")
        if account.get("trading_blocked") or account.get("account_blocked"):
            raise AuthError("Alpaca account is blocked from trading")
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False

    async def aclose(self) -> None:
        self._connected = False
        await self._rest.aclose()
        await self._data.aclose()

    async def health(self) -> HealthStatus:
        now = self._clock.now()
        try:
            account = await self._rest.request("GET", "/v2/account")
        except AdapterError as exc:
            return HealthStatus(ok=False, detail=str(exc), checked_at=now)
        blocked = bool(account.get("trading_blocked")) or str(account.get("status")) != "ACTIVE"
        env = "paper" if self.paper else "LIVE"
        detail = f"{env} account {account.get('status')}" + ("; trading blocked" if blocked else "")
        return HealthStatus(ok=self._connected and not blocked, detail=detail, checked_at=now)

    # ------------------------------------------------------------------ account
    async def account_summary(self) -> AccountSummary:
        self._require()
        a = await self._rest.request("GET", "/v2/account")
        ccy = str(a.get("currency", "USD"))
        equity, cash = to_decimal(a["equity"]), to_decimal(a["cash"])
        initial = to_decimal(a.get("initial_margin") or 0)
        bp = to_decimal(a["buying_power"]) if a.get("buying_power") is not None else None
        return AccountSummary(
            account_id=str(a.get("account_number") or a.get("id", "alpaca")),
            broker=self.name,
            equity=Money(amount=equity, currency=ccy),
            cash=Money(amount=cash, currency=ccy),
            margin_used=Money(amount=initial, currency=ccy),
            margin_available=Money(amount=max(Decimal(0), equity - initial), currency=ccy),
            buying_power=Money(amount=bp, currency=ccy) if bp is not None else None,
            as_of=self._clock.now(),
        )

    async def positions(self) -> list[Position]:
        self._require()
        await self._ensure_master()
        out: list[Position] = []
        for row in await self._rest.request("GET", "/v2/positions"):
            qty = to_decimal(row["qty"])
            qty = -abs(qty) if str(row.get("side")) == "short" else qty
            if qty == 0:
                continue
            key = self._key(row)
            spec = self._specs.get(key)
            if spec is None:  # never guess an instrument's identity
                raise AdapterError(f"position in {key} is not in the instrument master; refresh it")
            unrealized = row.get("unrealized_pl")
            out.append(
                Position(
                    instrument=spec.instrument,
                    quantity=qty,
                    avg_price=to_decimal(row["avg_entry_price"]),
                    mark_price=to_decimal(row["current_price"])
                    if row.get("current_price")
                    else None,
                    unrealized_pnl=Money(amount=to_decimal(unrealized), currency="USD")
                    if unrealized
                    else None,
                    broker=self.name,
                    account_id="alpaca",
                    updated_at=self._clock.now(),
                )
            )
        return out

    # ------------------------------------------------------------------ orders
    def _order_body(self, req: OrderRequest) -> dict[str, Any]:
        crypto = req.instrument.asset_class.value == "CRYPTO"
        body: dict[str, Any] = {
            "symbol": req.instrument.symbol,
            "qty": mapping.qty_text(req.quantity),
            "side": req.side.value.lower(),
            "type": mapping.order_type_for(req.order_type),
            "time_in_force": mapping.tif_for(req.time_in_force, crypto=crypto),
            "client_order_id": req.client_order_id,
        }
        if req.limit_price is not None:
            body["limit_price"] = format(req.limit_price, "f")
        if req.stop_price is not None:
            body["stop_price"] = format(req.stop_price, "f")
        if req.order_type is OrderType.TRAILING_STOP:
            body["trail_price"] = format(req.trail_amount, "f")
        if self._extended_hours and req.order_type is OrderType.LIMIT and not crypto:
            body["extended_hours"] = True
        return body

    async def place_order(self, req: OrderRequest) -> OrderAck:
        self._require()
        body = self._order_body(req)
        if self._guard_duplicates and await self.order_status(req.client_order_id) is not None:
            raise OrderRejectedError(f"order {req.client_order_id} already exists", "DUPLICATE")
        row = await self._rest.request("POST", "/v2/orders", json_body=body, mutating=True)
        return OrderAck(
            client_order_id=req.client_order_id,
            broker_order_id=str(row["id"]),
            status=mapping.status_for(row),
            received_at=self._clock.now(),
        )

    async def modify_order(self, broker_order_id: str, changes: OrderChanges) -> OrderAck:
        """Replace.  The broker assigns a **new order id** (returned in the ack)."""
        self._require()
        body: dict[str, Any] = {}
        if changes.quantity is not None:
            body["qty"] = mapping.qty_text(changes.quantity)
        if changes.limit_price is not None:
            body["limit_price"] = format(changes.limit_price, "f")
        if changes.stop_price is not None:
            body["stop_price"] = format(changes.stop_price, "f")
        if changes.time_in_force is not None:
            body["time_in_force"] = mapping.tif_for(changes.time_in_force, crypto=False)
        if changes.order_type is not None:
            raise NotSupportedError("Alpaca cannot change the order type of a working order")
        if not body:
            raise OrderRejectedError("nothing to modify", "EMPTY")
        row = await self._rest.request(
            "PATCH", f"/v2/orders/{broker_order_id}", json_body=body, mutating=True
        )
        return OrderAck(
            client_order_id="",
            broker_order_id=str(row["id"]),
            status=mapping.status_for(row),
            received_at=self._clock.now(),
        )

    async def cancel_order(self, broker_order_id: str) -> None:
        self._require()
        await self._rest.request("DELETE", f"/v2/orders/{broker_order_id}", mutating=True, raw=True)

    async def _root_ref(self, row: dict[str, Any]) -> str | None:
        """Our client id for an order that may be a replacement (walk back via ``replaces``)."""
        for _ in range(_CHAIN_LIMIT):
            parent = row.get("replaces")
            if not parent:
                return str(row["client_order_id"]) if row.get("client_order_id") else None
            try:
                row = await self._rest.request("GET", f"/v2/orders/{parent}")
            except OrderRejectedError:
                return None
        return None

    async def open_orders(self) -> list[BrokerOrder]:
        self._require()
        await self._ensure_master()
        rows = await self._rest.request(
            "GET", "/v2/orders", params={"status": "open", "limit": "500", "direction": "asc"}
        )
        out = []
        for row in rows:
            out.append(
                mapping.to_broker_order(
                    row, client_ref=await self._root_ref(row), key=self._key(row)
                )
            )
        return [o for o in out if o.status in _OPEN]

    async def order_status(self, client_order_id: str) -> BrokerOrder | None:
        self._require()
        await self._ensure_master()
        try:
            row = await self._rest.request(
                "GET", "/v2/orders:by_client_order_id", params={"client_order_id": client_order_id}
            )
        except OrderRejectedError as exc:
            if exc.code == "404":
                return None
            raise
        for _ in range(_CHAIN_LIMIT):  # follow replacements so the original id keeps resolving
            child = row.get("replaced_by")
            if not child:
                break
            row = await self._rest.request("GET", f"/v2/orders/{child}")
        return mapping.to_broker_order(row, client_ref=client_order_id, key=self._key(row))

    # ------------------------------------------------------------------ fills
    async def executions_since(self, since: datetime) -> list[Fill]:
        """Fill activities after ``since`` (recovers fills missed while disconnected)."""
        self._require()
        await self._ensure_master()
        rows = await self._rest.request(
            "GET",
            "/v2/account/activities/FILL",
            params={"after": since.astimezone(UTC).isoformat(), "direction": "asc"},
        )
        return [self._activity_fill(r) for r in rows]

    def _activity_fill(self, r: dict[str, Any]) -> Fill:
        ts = mapping.parse_time(str(r["transaction_time"]))
        key = self._key(r)
        return Fill(
            fill_id=str(r["id"]),
            broker=self.name,
            broker_order_id=str(r["order_id"]),
            instrument_key=key,
            side=Side(str(r["side"]).upper()),
            quantity=to_decimal(r["qty"]),
            price=to_decimal(r["price"]),
            exchange_ts=ts,
            receive_ts=self._clock.now(),
        )

    async def stream_fills(self) -> AsyncIterator[Fill]:
        """Fills from the ``trade_updates`` websocket.  Ends with ``TransientError`` if the socket
        drops: reconnecting (and recovering via ``executions_since``) is the OMS's job - it is the
        single reconnect owner (bug class #14)."""
        self._require()
        await self._ensure_master()
        ws = await self._ws_connect(self._ws_url)
        try:
            await ws.send(
                json.dumps({"action": "auth", "key": self._key_id, "secret": self._secret.reveal()})
            )
            await ws.send(json.dumps({"action": "listen", "data": {"streams": ["trade_updates"]}}))
            while True:
                try:
                    raw = await ws.recv()
                except Exception as exc:  # any socket failure: surface as "not delivered"
                    raise TransientError(
                        f"trade_updates stream dropped: {type(exc).__name__}"
                    ) from exc
                message = json.loads(
                    raw.decode() if isinstance(raw, bytes) else raw, parse_float=Decimal
                )
                fill = self._stream_fill(message)
                if fill is not None:
                    yield fill
        finally:
            await ws.close()

    def _stream_fill(self, message: dict[str, Any]) -> Fill | None:
        if (
            message.get("stream") == "authorization"
            and message.get("data", {}).get("status") == "unauthorized"
        ):
            raise AuthError("Alpaca stream rejected the credentials")
        data = message.get("data", {})
        if message.get("stream") != "trade_updates" or data.get("event") not in (
            "fill",
            "partial_fill",
        ):
            return None
        order = data["order"]
        return Fill(
            fill_id=str(data["execution_id"]),
            broker=self.name,
            client_order_id=str(order.get("client_order_id") or "") or None,
            broker_order_id=str(order["id"]),
            instrument_key=self._key(order),
            side=Side(str(order["side"]).upper()),
            quantity=to_decimal(data["qty"]),
            price=to_decimal(data["price"]),
            exchange_ts=mapping.parse_time(str(data["timestamp"])),
            receive_ts=self._clock.now(),
        )

    # ------------------------------------------------------------------ market data
    async def stream_quotes(self, instruments: list[Instrument]) -> AsyncIterator[Quote]:
        """Polls snapshots (REST): ``/v2/stocks/snapshots`` and, for crypto pairs,
        ``/v1beta3/crypto/us/snapshots`` (docs read 2026-10-03; its answer nests the symbols under
        ``snapshots``).  Streaming market data over websocket is a TODO."""
        self._require()
        stocks = [i.symbol for i in instruments if i.asset_class.value != "CRYPTO"]
        crypto = [i.symbol for i in instruments if i.asset_class.value == "CRYPTO"]
        while self._connected:
            snaps: dict[str, Any] = {}
            if stocks:
                snaps.update(
                    await self._data.request(
                        "GET",
                        "/v2/stocks/snapshots",
                        params={"symbols": ",".join(stocks), "feed": self._feed},
                    )
                    or {}
                )
            if crypto:
                page = await self._data.request(
                    "GET", CRYPTO_SNAPSHOTS, params={"symbols": ",".join(crypto)}
                )
                snaps.update((page or {}).get("snapshots") or {})
            now = self._clock.now()
            for inst in instruments:
                snap = snaps.get(inst.symbol)
                if not snap:
                    continue
                q, t = snap.get("latestQuote") or {}, snap.get("latestTrade") or {}
                stamp = q.get("t") or t.get("t")
                if stamp is None:
                    continue
                yield Quote(
                    instrument_key=inst.key,
                    bid=to_decimal(q["bp"]) if q.get("bp") else None,
                    ask=to_decimal(q["ap"]) if q.get("ap") else None,
                    last=to_decimal(t["p"]) if t.get("p") else None,
                    bid_size=to_decimal(q["bs"]) if q.get("bs") is not None else None,
                    ask_size=to_decimal(q["as"]) if q.get("as") is not None else None,
                    exchange_ts=mapping.parse_time(str(stamp)),
                    receive_ts=now,
                )
            await asyncio.sleep(1)

    async def history(
        self, inst: Instrument, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        self._require()
        crypto = inst.asset_class.value == "CRYPTO"
        params: dict[str, str] = {
            "symbols": inst.symbol,
            "timeframe": mapping.TIMEFRAMES[tf],
            "start": start.astimezone(UTC).isoformat(),
            "end": end.astimezone(UTC).isoformat(),
            "limit": "10000",
        }
        if not crypto:  # crypto bars take no feed or adjustment (docs read 2026-10-03)
            params.update(adjustment="raw", feed=self._feed)
        path = CRYPTO_BARS if crypto else "/v2/stocks/bars"
        bars: list[Bar] = []
        now = self._clock.now()
        while True:
            page = await self._data.request("GET", path, params=params)
            for b in (page.get("bars") or {}).get(inst.symbol, []):
                bars.append(
                    Bar(
                        instrument_key=inst.key,
                        timeframe=tf,
                        open=to_decimal(b["o"]),
                        high=to_decimal(b["h"]),
                        low=to_decimal(b["l"]),
                        close=to_decimal(b["c"]),
                        volume=to_decimal(b["v"]),
                        exchange_ts=mapping.parse_time(str(b["t"])),
                        receive_ts=now,
                    )
                )
            token = page.get("next_page_token")
            if not token:
                return bars
            params["page_token"] = str(token)

    async def option_chain(
        self, underlying: str, *, expiry_from: date, expiry_to: date
    ) -> OptionChain:
        """Tradable option contracts with their latest quotes (docs read 2026-10-09): contracts from
        ``GET /v2/options/contracts`` (strike, expiry, multiplier, tradable), quotes and implied
        volatility from ``GET /v1beta1/options/snapshots/{underlying}``, joined by contract symbol.
        A contract without a snapshot, or without a quote time, is left out - never priced by guess."""
        self._require()
        window = {
            "expiration_date_gte": expiry_from.isoformat(),
            "expiration_date_lte": expiry_to.isoformat(),
        }
        contracts: dict[str, dict[str, Any]] = {}
        params: dict[str, str] = {"underlying_symbols": underlying, "limit": "10000", **window}
        while True:
            page = await self._rest.request("GET", "/v2/options/contracts", params=params)
            for row in page.get("option_contracts") or []:
                if row.get("tradable"):
                    contracts[str(row["symbol"])] = row
            token = page.get("next_page_token")
            if not token:
                break
            params["page_token"] = str(token)
        snapshots: dict[str, dict[str, Any]] = {}
        params = {"feed": self._option_feed, "limit": "1000", **window}
        while True:
            page = await self._data.request(
                "GET", f"/v1beta1/options/snapshots/{underlying}", params=params
            )
            snapshots.update(page.get("snapshots") or {})
            token = page.get("next_page_token")
            if not token:
                break
            params["page_token"] = str(token)
        quotes: list[OptionQuote] = []
        for symbol, row in contracts.items():
            quote = (snapshots.get(symbol) or {}).get("latestQuote") or {}
            if not quote.get("t"):
                continue
            bid, ask = to_decimal(quote.get("bp") or 0), to_decimal(quote.get("ap") or 0)
            iv = (snapshots.get(symbol) or {}).get("impliedVolatility")
            spec = InstrumentSpec(
                instrument=Instrument(
                    symbol=symbol,
                    exchange="XCBO",
                    asset_class=AssetClass.OPTION,
                    currency="USD",
                    underlying=str(row["underlying_symbol"]),
                    expiry=date.fromisoformat(str(row["expiration_date"])),
                    strike=to_decimal(row["strike_price"]),
                    option_type=OptionType(str(row["type"]).upper()),
                ),
                multiplier=to_decimal(row.get("multiplier") or row.get("size") or 100),
                allows_short=True,
            )
            quotes.append(
                OptionQuote(
                    spec,
                    bid if bid > 0 else None,
                    ask if ask > 0 else None,
                    to_decimal(iv) if iv is not None else None,
                    mapping.parse_time(str(quote["t"])),
                )
            )
        return OptionChain(underlying, self._clock.now(), tuple(quotes))

    async def _ensure_master(self) -> None:
        if not self._specs:
            await self.instrument_master()

    async def instrument_master(self) -> list[InstrumentSpec]:
        self._require()
        today = self._clock.now().date()
        specs: list[InstrumentSpec] = []
        for asset_class in ("us_equity", "crypto"):
            rows = await self._rest.request(
                "GET", "/v2/assets", params={"status": "active", "asset_class": asset_class}
            )
            specs.extend(
                s for s in (mapping.spec_from_asset(r, today) for r in rows) if s is not None
            )
        self._specs = {s.key: s for s in specs}
        self._by_symbol = {s.instrument.symbol: s.key for s in specs}
        return specs

    async def is_market_open(self) -> bool:
        clock = await self._rest.request("GET", "/v2/clock")
        return bool(clock["is_open"])

    async def market_hours_note(self) -> timedelta:
        clock = await self._rest.request("GET", "/v2/clock")
        return mapping.parse_time(str(clock["next_open"])) - self._clock.now()


def _map_error(status: int, body: Any, text: str) -> AdapterError | None:
    """Alpaca errors are ``{"code": 40010001, "message": "..."}``: 401/403 auth, 404 not found,
    400/422 validation."""
    message = text[:200]
    code = str(status)
    if isinstance(body, dict):
        message = str(body.get("message", message))
        if status != 404:
            code = str(body.get("code", status))
    if status in (401, 403):
        return AuthError(f"Alpaca rejected the credentials: {message}")
    if status in (400, 404, 422):
        return OrderRejectedError(message, code)
    return None
