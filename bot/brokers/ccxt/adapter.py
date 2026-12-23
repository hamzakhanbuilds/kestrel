"""CCXT adapter: spot trading on any exchange CCXT supports (Binance, Bybit, Kraken, ...).

Facts established from the installed CCXT source/behaviour (ccxt 4.5.x, 2026-10-01):

* Numbers come back as ``float`` unless ``exchange.number`` is changed; we set ``number = str`` so
  every value arrives as decimal text and is parsed with ``to_decimal`` (never a float).
* Error classes (``ccxt.base.errors``): ``NetworkError`` (and ``RequestTimeout``,
  ``ExchangeNotAvailable``, ``DDoSProtection``, ``RateLimitExceeded``, ``InvalidNonce``) derive from
  ``OperationFailed``; ``ExchangeError`` covers refusals (``InvalidOrder``, ``InsufficientFunds``,
  ``OrderNotFound``, ``DuplicateOrderId``, ``AuthenticationError`` ...).  A network-class failure
  on a mutating call is **ambiguous** - CCXT cannot say whether the request reached the exchange.
* ``enableRateLimit`` makes CCXT throttle itself using the exchange's published weights; the adapter
  refuses to connect with it off.
* ``clientOrderId`` is a unified ``create_order`` param; most exchanges cap its length/charset, so
  ``client_ref`` keeps the id as is up to 32 characters.

Scope: **spot only**.  Derivatives, margin and lending are not mapped (markets that are not spot are
skipped in the instrument master).  Positions are *holdings* (spot has no position concept); the
cost basis is unknown, so ``avg_price`` is the mark and unrealised P&L is ``None``.  Streams are
polled (CCXT Pro websockets are a later addition).  Because ``fetch_order`` by client id is not
unified across exchanges, ``order_status`` searches open and closed orders of the *symbols it
knows*; if it cannot establish where to look it raises ``AmbiguousError`` rather than answering
"no such order".
"""

from __future__ import annotations

import asyncio
import importlib
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from bot.brokers import ccxt as _pkg  # noqa: F401  (package marker)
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
from bot.brokers.ccxt import mapping
from bot.core.clock import Clock, SystemClock
from bot.core.decimals import ZERO
from bot.core.enums import Capability, OrderType, Side, Timeframe
from bot.core.extras import missing_extra
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.market import Bar, Quote
from bot.core.money import Money
from bot.core.orders import AccountSummary, Fill, OrderAck, OrderRequest, Position
from bot.core.secrets import Secret

__all__ = ["CcxtAdapter"]

_OPEN_LIMIT = 500
_REF_MAX = 32


def _map_error(exc: Exception, *, mutating: bool) -> AdapterError:  # noqa: PLR0911
    """CCXT exception -> our taxonomy.  Name-based so the adapter can be tested with fakes and does
    not import ccxt at module load."""
    names = {c.__name__ for c in type(exc).__mro__}
    text = f"{type(exc).__name__}: {str(exc)[:200]}"
    if "AuthenticationError" in names:  # includes PermissionDenied, AccountSuspended
        return AuthError(text)
    if names & {"RateLimitExceeded", "DDoSProtection"}:
        return RateLimitError(text, timedelta(seconds=2))
    if "DuplicateOrderId" in names:
        return OrderRejectedError(text, "DUPLICATE")
    if "OrderNotFound" in names:
        return OrderRejectedError(text, "NOT_FOUND")
    if "NotSupported" in names:
        return NotSupportedError(text)
    if "NetworkError" in names or names & {"BadResponse", "NullResponse"}:
        return AmbiguousError(text) if mutating else TransientError(text)
    if "ExchangeError" in names:  # InvalidOrder, InsufficientFunds, BadRequest, BadSymbol, ...
        return OrderRejectedError(text, type(exc).__name__)
    return AdapterError(text)


async def fetch_bars(
    call: Any,
    clock: Clock,
    inst: Instrument,
    *,
    symbol: str,
    tf: Timeframe,
    start: datetime,
    end: datetime,
) -> list[Bar]:
    """Completed bars of ``symbol`` (the venue's name for ``inst``), paging through ``fetch_ohlcv``."""
    if tf not in mapping.TIMEFRAMES:
        raise NotSupportedError(f"timeframe {tf.value} is not available")
    now = clock.now()
    step = tf.duration
    cursor, bars = int(start.timestamp() * 1000), {}
    end_ms = int(end.timestamp() * 1000)
    while cursor < end_ms:
        rows = await call("fetch_ohlcv", symbol, mapping.TIMEFRAMES[tf], cursor, 1000)
        if not rows:
            break
        for ts, o, h, low, c, v in (r[:6] for r in rows):
            opened = datetime.fromtimestamp(int(ts) / 1000, UTC)
            if int(ts) >= end_ms or opened + step > now:
                continue  # outside the range, or not yet complete
            po, ph, pl, pc, pv = (mapping.dec(x) for x in (o, h, low, c, v))
            if po is None or ph is None or pl is None or pc is None or pv is None:
                continue
            bars[int(ts)] = Bar(
                instrument_key=inst.key,
                timeframe=tf,
                open=po,
                high=ph,
                low=pl,
                close=pc,
                volume=pv,
                exchange_ts=opened,
                receive_ts=now,
            )
        last = int(rows[-1][0])
        if last + 1 <= cursor:
            break
        cursor = last + 1
    return [bars[k] for k in sorted(bars)]


class CcxtAdapter:
    name: str

    def __init__(
        self,
        exchange_id: str = "binance",
        *,
        api_key: str = "",
        secret: Secret | None = None,
        password: Secret | None = None,
        paper: bool = True,
        exchange: Any = None,
        clock: Clock | None = None,
        symbols: Sequence[str] = (),
        quote_asset: str = "USDT",
        dust_value: Decimal = Decimal(1),
        guard_duplicates: bool = True,
        poll_seconds: float = 2.0,
    ) -> None:
        self.exchange_id = exchange_id
        self.name = f"ccxt:{exchange_id}"
        self.paper = paper
        self.capabilities = frozenset({Capability.CRYPTO, *([Capability.PAPER] if paper else [])})
        self._api_key, self._secret, self._password = api_key, secret, password
        self._ex: Any = exchange
        self._clock: Clock = clock or SystemClock()
        self._hints = list(symbols)
        self._quote_asset = quote_asset.upper()
        self._dust = dust_value
        self._guard = guard_duplicates
        self._poll = poll_seconds
        self._connected = False
        self._specs: dict[str, InstrumentSpec] = {}
        self._oid_symbol: dict[str, str] = {}  # broker order id -> symbol
        self._cid_symbol: dict[str, str] = {}  # client ref -> symbol
        self._oid_ref: dict[str, str] = {}  # broker order id -> client ref

    # ------------------------------------------------------------------ plumbing
    def client_ref(self, client_order_id: str) -> str:
        return client_order_id if len(client_order_id) <= _REF_MAX else client_order_id[-_REF_MAX:]

    def _require(self) -> None:
        if not self._connected:
            raise TransientError("ccxt adapter is not connected")

    def _make_exchange(self) -> Any:
        try:
            module = importlib.import_module("ccxt.async_support")
        except ModuleNotFoundError as exc:
            raise AdapterError(missing_extra("crypto", "Crypto exchange support")) from exc
        cls = getattr(module, self.exchange_id, None)
        if cls is None:
            raise AdapterError(f"ccxt has no exchange {self.exchange_id!r}")
        config: dict[str, Any] = {"enableRateLimit": True, "apiKey": self._api_key}
        if self._secret is not None:
            config["secret"] = self._secret.reveal()
        if self._password is not None:
            config["password"] = self._password.reveal()
        ex = cls(config)
        ex.number = str  # decimal text, never float
        ex.options = {**getattr(ex, "options", {}), "warnOnFetchOpenOrdersWithoutSymbol": False}
        if self.paper:
            try:
                ex.set_sandbox_mode(True)
            except Exception as exc:
                raise NotSupportedError(
                    f"{self.exchange_id} has no sandbox; there is no paper environment for it"
                ) from exc
        return ex

    async def _call(self, name: str, *args: Any, mutating: bool = False, **kwargs: Any) -> Any:
        try:
            return await getattr(self._ex, name)(*args, **kwargs)
        except AdapterError:
            raise
        except Exception as exc:
            raise _map_error(exc, mutating=mutating) from exc

    def _remember(self, row: dict[str, Any]) -> None:
        oid, symbol = row.get("id"), row.get("symbol")
        if oid is None or not symbol:
            return
        self._oid_symbol[str(oid)] = str(symbol)
        ref = row.get("clientOrderId")
        if ref:
            self._cid_symbol[str(ref)] = str(symbol)
            self._oid_ref[str(oid)] = str(ref)

    def _tracked(self) -> list[str]:
        return sorted({*self._hints, *self._oid_symbol.values(), *self._cid_symbol.values()})

    # ------------------------------------------------------------------ connection / health
    async def connect(self) -> None:
        if self._ex is None:
            self._ex = self._make_exchange()
        if not getattr(self._ex, "enableRateLimit", False):
            raise AdapterError("refusing to connect with CCXT's built-in rate limiter disabled")
        await self._call("load_markets")
        await self.instrument_master()
        await self._call("fetch_balance")  # proves the credentials work
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False

    async def aclose(self) -> None:
        self._connected = False
        if self._ex is not None:
            await self._ex.close()

    async def health(self) -> HealthStatus:
        now = self._clock.now()
        started = now
        try:
            await self._call("fetch_time")
            status: Any = None
            if self._ex.has.get("fetchStatus"):
                status = await self._call("fetch_status")
        except AdapterError as exc:
            return HealthStatus(ok=False, detail=str(exc), checked_at=now)
        maintenance = bool(status) and str(status.get("status")) not in ("ok", "None")
        env = "sandbox" if self.paper else "LIVE"
        elapsed = Decimal(str((self._clock.now() - started).total_seconds() * 1000))
        return HealthStatus(
            ok=self._connected and not maintenance,
            detail=f"{self.exchange_id} {env}" + ("; maintenance" if maintenance else ""),
            checked_at=now,
            latency_ms=max(ZERO, elapsed),
            restart_window=maintenance,
        )

    # ------------------------------------------------------------------ key permissions
    async def withdrawals_disabled(self) -> bool | None:
        """``True``/``False`` when the venue exposes the API key's permissions, ``None`` when it cannot be checked.

        Binance documents ``GET /sapi/v1/account/apiRestrictions`` with ``enableWithdrawals`` (read 2026-10-02; ccxt method
        ``sapiGetAccountApiRestrictions``).  Other venues: not checkable through ccxt here, so the preflight must say so.
        """
        self._require()
        if not self.exchange_id.startswith("binance") or not hasattr(
            self._ex, "sapiGetAccountApiRestrictions"
        ):
            return None
        res = await self._call("sapiGetAccountApiRestrictions")
        flag = res.get("enableWithdrawals") if isinstance(res, dict) else None
        if isinstance(flag, bool):
            return not flag
        if isinstance(flag, str) and flag.lower() in ("true", "false"):
            return flag.lower() == "false"
        return None  # an unexpected answer is "unknown", never "safe"

    # ------------------------------------------------------------------ account
    async def _prices(self, assets: Sequence[str]) -> dict[str, Decimal]:
        symbols = [
            f"{a}/{self._quote_asset}"
            for a in assets
            if f"{a}/{self._quote_asset}" in self._specs_by_symbol()
        ]
        if not symbols:
            return {}
        tickers = await self._call("fetch_tickers", symbols)
        out: dict[str, Decimal] = {}
        for symbol, row in tickers.items():
            price = mapping.dec(row.get("last")) or mapping.dec(row.get("close"))
            if price is not None and price > 0:
                out[str(symbol).split("/")[0]] = price
        return out

    def _specs_by_symbol(self) -> dict[str, InstrumentSpec]:
        return {s.instrument.symbol: s for s in self._specs.values()}

    async def _holdings(self) -> tuple[dict[str, Decimal], dict[str, Decimal]]:
        balance = await self._call("fetch_balance")
        total = {
            a: v
            for a, v in ((a, mapping.dec(x)) for a, x in (balance.get("total") or {}).items())
            if v
        }
        free = {
            a: v
            for a, v in ((a, mapping.dec(x)) for a, x in (balance.get("free") or {}).items())
            if v
        }
        return total, free

    async def account_summary(self) -> AccountSummary:
        self._require()
        total, free = await self._holdings()
        q = self._quote_asset
        others = [a for a in total if a != q]
        prices = await self._prices(others)
        equity = total.get(q, ZERO) + sum(
            (total[a] * prices[a] for a in others if a in prices), ZERO
        )
        cash = free.get(q, ZERO)
        # Holdings with no USDT market are left out of equity (conservative: smaller equity means
        # smaller positions and tighter limits).
        return AccountSummary(
            account_id=f"{self.exchange_id}",
            broker=self.name,
            equity=Money(amount=equity, currency=q),
            cash=Money(amount=cash, currency=q),
            margin_used=Money(amount=ZERO, currency=q),
            margin_available=Money(amount=cash, currency=q),
            as_of=self._clock.now(),
        )

    async def positions(self) -> list[Position]:
        self._require()
        total, _ = await self._holdings()
        q = self._quote_asset
        held = [a for a in total if a != q]
        prices = await self._prices(held)
        by_symbol = self._specs_by_symbol()
        out: list[Position] = []
        for asset in sorted(held):
            symbol = f"{asset}/{q}"
            spec, price = by_symbol.get(symbol), prices.get(asset)
            if spec is None or price is None:
                continue  # no tradable USDT market: not a position this bot can manage
            if total[asset] * price < self._dust:
                continue  # dust
            out.append(
                Position(
                    instrument=spec.instrument,
                    quantity=total[asset],
                    avg_price=price,  # spot has no cost basis; the mark stands in
                    mark_price=price,
                    broker=self.name,
                    account_id=self.exchange_id,
                    updated_at=self._clock.now(),
                )
            )
        return out

    # ------------------------------------------------------------------ orders
    def _order_args(self, req: OrderRequest) -> tuple[str, str, str | None, dict[str, Any]]:
        params: dict[str, Any] = {"clientOrderId": self.client_ref(req.client_order_id)}
        otype = req.order_type
        if otype is OrderType.TRAILING_STOP:
            raise NotSupportedError("trailing stops are not mapped for CCXT venues")
        try:
            params["timeInForce"] = mapping.tif_param(req.time_in_force)
        except ValueError as exc:
            raise OrderRejectedError(str(exc), "TIF") from exc
        if otype in (OrderType.STOP, OrderType.STOP_LIMIT):
            if req.stop_price is None:
                raise OrderRejectedError("stop order without a stop price", "STOP_PRICE")
            params["triggerPrice"] = format(req.stop_price, "f")
        kind = "market" if otype in (OrderType.MARKET, OrderType.STOP) else "limit"
        if kind == "market":
            params.pop("timeInForce", None)  # not meaningful for market orders
        price = (
            format(req.limit_price, "f")
            if kind == "limit" and req.limit_price is not None
            else None
        )
        if kind == "limit" and price is None:
            raise OrderRejectedError("limit order without a limit price", "LIMIT_PRICE")
        return kind, req.side.value.lower(), price, params

    async def place_order(self, req: OrderRequest) -> OrderAck:
        self._require()
        symbol = req.instrument.symbol
        if f"CRYPTO:{symbol}" not in self._specs:
            raise OrderRejectedError(f"{symbol} is not in the instrument master", "UNKNOWN_SYMBOL")
        kind, side, price, params = self._order_args(req)
        self._cid_symbol[self.client_ref(req.client_order_id)] = symbol
        if self._guard and await self._find(req.client_order_id, [symbol]) is not None:
            raise OrderRejectedError(f"order {req.client_order_id} already exists", "DUPLICATE")
        row = await self._call(
            "create_order",
            symbol,
            kind,
            side,
            mapping.qty_text(req.quantity),
            price,
            params,
            mutating=True,
        )
        self._remember(
            {
                **row,
                "symbol": row.get("symbol") or symbol,
                "clientOrderId": row.get("clientOrderId") or params["clientOrderId"],
            }
        )
        order = mapping.to_broker_order(
            {
                **row,
                "symbol": row.get("symbol") or symbol,
                "amount": row.get("amount") or mapping.qty_text(req.quantity),
                "side": side,
                "status": row.get("status") or "open",
            },
            now=self._clock.now(),
        )
        return OrderAck(
            client_order_id=req.client_order_id,
            broker_order_id=order.broker_order_id,
            status=order.status,
            received_at=self._clock.now(),
        )

    async def cancel_order(self, broker_order_id: str) -> None:
        self._require()
        symbol = await self._symbol_of(broker_order_id)
        await self._call("cancel_order", broker_order_id, symbol, mutating=True)

    async def modify_order(self, broker_order_id: str, changes: OrderChanges) -> OrderAck:
        self._require()
        if not self._ex.has.get("editOrder"):
            raise NotSupportedError(f"{self.exchange_id} cannot edit orders; cancel and replace")
        if changes.order_type is not None or changes.time_in_force is not None:
            raise NotSupportedError("only quantity and price can be changed")
        symbol = await self._symbol_of(broker_order_id)
        current = await self._call("fetch_order", broker_order_id, symbol)
        qty = (
            changes.quantity if changes.quantity is not None else mapping.dec(current.get("amount"))
        )
        price = (
            changes.limit_price
            if changes.limit_price is not None
            else mapping.dec(current.get("price"))
        )
        if qty is None or price is None:
            raise OrderRejectedError("cannot modify: the order has no price/quantity", "MODIFY")
        row = await self._call(
            "edit_order",
            broker_order_id,
            symbol,
            str(current.get("type") or "limit"),
            str(current.get("side")),
            mapping.qty_text(qty),
            format(price, "f"),
            {},
            mutating=True,
        )
        self._remember({**row, "symbol": row.get("symbol") or symbol})
        new_id = str(row.get("id") or broker_order_id)
        if new_id != broker_order_id and broker_order_id in self._oid_ref:
            self._oid_ref[new_id] = self._oid_ref[broker_order_id]  # keep resolving our client id
        return OrderAck(
            client_order_id=self._oid_ref.get(new_id, ""),
            broker_order_id=new_id,
            status=mapping.to_broker_order(
                {
                    **current,
                    **row,
                    "symbol": symbol,
                    "amount": row.get("amount") or current.get("amount"),
                },
                now=self._clock.now(),
            ).status,
            received_at=self._clock.now(),
        )

    async def _symbol_of(self, broker_order_id: str) -> str:
        if broker_order_id not in self._oid_symbol:
            await self.open_orders()  # learns symbols of everything working
        symbol = self._oid_symbol.get(broker_order_id)
        if symbol is None:
            raise OrderRejectedError(
                f"order {broker_order_id} is not known (not open)", "NOT_FOUND"
            )
        return symbol

    async def open_orders(self) -> list[BrokerOrder]:
        self._require()
        rows = await self._call("fetch_open_orders")
        out = []
        for row in rows:
            self._remember(row)
            out.append(mapping.to_broker_order(row, now=self._clock.now()))
        return out

    async def _find(self, client_order_id: str, symbols: Sequence[str]) -> BrokerOrder | None:
        ref = self.client_ref(client_order_id)
        for symbol in symbols:
            rows = list(await self._call("fetch_open_orders", symbol))
            if self._ex.has.get("fetchClosedOrders"):
                rows += list(await self._call("fetch_closed_orders", symbol, None, _OPEN_LIMIT))
            if self._ex.has.get("fetchCanceledOrders"):
                rows += list(await self._call("fetch_canceled_orders", symbol, None, _OPEN_LIMIT))
            for row in rows:
                self._remember(row)
                if str(row.get("clientOrderId") or "") == ref:
                    return mapping.to_broker_order(row, now=self._clock.now())
        return None

    async def order_status(self, client_order_id: str) -> BrokerOrder | None:
        self._require()
        ref = self.client_ref(client_order_id)
        symbols = [self._cid_symbol[ref]] if ref in self._cid_symbol else self._tracked()
        if not symbols:
            raise AmbiguousError(
                "cannot tell which market to search for this client id (a restart lost the "
                "mapping and no symbols were configured): pass symbols=[...] to the adapter"
            )
        found = await self._find(client_order_id, symbols)
        if found is None and ref not in self._cid_symbol and not self._hints:
            raise AmbiguousError(
                "order not found among the symbols this adapter knows; it may be on another market"
            )
        return found

    # ------------------------------------------------------------------ fills
    async def executions_since(self, since: datetime) -> list[Fill]:
        self._require()
        out: list[Fill] = []
        for symbol in self._tracked():
            trades = await self._call("fetch_my_trades", symbol, int(since.timestamp() * 1000))
            out.extend(f for f in (self._fill(t) for t in trades) if f is not None)
        return sorted(out, key=lambda f: f.exchange_ts)

    def _fill(self, trade: dict[str, Any]) -> Fill | None:
        qty, price = mapping.dec(trade.get("amount")), mapping.dec(trade.get("price"))
        oid = trade.get("order")
        if qty is None or qty <= 0 or price is None or oid is None or trade.get("id") is None:
            return None
        symbol = str(trade["symbol"])
        fee = trade.get("fee") or {}
        cost, ccy = mapping.dec(fee.get("cost")), str(fee.get("currency") or "")
        ts = trade.get("timestamp")
        when = datetime.fromtimestamp(int(ts) / 1000, UTC) if ts else self._clock.now()
        fees = None
        if cost is not None and ccy:
            try:
                fees = Money(amount=cost, currency=ccy.upper())
            except ValueError:
                fees = None  # a fee in an unregistered token: recorded as missing, not guessed
        return Fill(
            fill_id=str(trade["id"]),
            broker=self.name,
            client_order_id=self._oid_ref.get(str(oid)),
            broker_order_id=str(oid),
            instrument_key=mapping.instrument_key(symbol),
            side=Side.BUY if str(trade.get("side")).lower() == "buy" else Side.SELL,
            quantity=qty,
            price=price,
            fees=fees,
            exchange_ts=when,
            receive_ts=self._clock.now(),
        )

    async def stream_fills(self) -> AsyncIterator[Fill]:
        """Polls ``fetch_my_trades`` for the symbols this adapter tracks.  Raises ``TransientError``
        on failure: reconnecting and catching up (``executions_since``) is the OMS's job."""
        self._require()
        seen: set[str] = set()
        since = self._clock.now() - timedelta(seconds=30)
        while self._connected:
            poll_started = self._clock.now()
            for fill in await self.executions_since(since):
                if fill.fill_id not in seen:
                    seen.add(fill.fill_id)
                    yield fill
            since = poll_started - timedelta(seconds=10)  # overlap; dedupe by trade id
            await asyncio.sleep(self._poll)

    # ------------------------------------------------------------------ market data
    async def stream_quotes(self, instruments: list[Instrument]) -> AsyncIterator[Quote]:
        self._require()
        symbols = [i.symbol for i in instruments]
        while self._connected:
            tickers = await self._call("fetch_tickers", symbols)
            now = self._clock.now()
            for symbol in symbols:
                t = tickers.get(symbol)
                if not t:
                    continue
                stamp = t.get("timestamp")
                yield Quote(
                    instrument_key=mapping.instrument_key(symbol),
                    bid=mapping.dec(t.get("bid")),
                    ask=mapping.dec(t.get("ask")),
                    last=mapping.dec(t.get("last")),
                    bid_size=mapping.dec(t.get("bidVolume")),
                    ask_size=mapping.dec(t.get("askVolume")),
                    exchange_ts=datetime.fromtimestamp(int(stamp) / 1000, UTC) if stamp else now,
                    receive_ts=now,
                )
            await asyncio.sleep(self._poll)

    async def history(
        self, inst: Instrument, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        self._require()
        return await fetch_bars(
            self._call, self._clock, inst, symbol=inst.symbol, tf=tf, start=start, end=end
        )

    async def instrument_master(self) -> list[InstrumentSpec]:
        if self._ex is None:
            raise TransientError("not connected")
        today = self._clock.now().date()
        mode = int(getattr(self._ex, "precisionMode", mapping.TICK_SIZE))
        specs = [
            s
            for s in (mapping.spec_from_market(m, mode, today) for m in self._ex.markets.values())
            if s is not None
        ]
        self._specs = {s.key: s for s in specs}
        return specs
