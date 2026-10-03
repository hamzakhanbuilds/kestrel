"""Tradier adapter: US equities and ETFs, sandbox and live.

Docs read 2026-10-02 (docs.tradier.com): get-account-orders, get-account-positions, get-quotes,
get-history, rate limiting.  The place-order and balances reference pages returned 404, so those parts
(form fields, ``tag``, the balances shape) are from the adapter author's knowledge and are **UNVERIFIED**
- run the contract suite against a sandbox account.

Facts used: Bearer token; ``https://api.tradier.com/v1`` (live) and ``https://sandbox.tradier.com/v1``;
rate limits 120 requests/minute (standard) and 60/minute (trading) in production, 60/minute in the sandbox;
a list endpoint returns ``orders.order`` / ``positions.position`` as an *object* when there is one item, a
list when there are several, and the string ``"null"`` when there are none.

Limits worth knowing:

* Orders are equities only here (options/multileg are not mapped); quantities are whole shares.
* The side must say whether it opens or closes a short (``sell_short`` / ``buy_to_cover``): the adapter
  asks for the current position before sending (one extra call).
* Tradier has no per-execution history with order ids.  Fills are *derived* from each order's cumulative
  ``exec_quantity``; the deltas are remembered in memory.  After a restart a partly filled order is
  reported again as one cumulative fill, which the OMS sees as an over-fill, flags, and a human resolves.
  Reconciliation of positions is the safety net.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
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
)
from bot.brokers.http import RestClient
from bot.brokers.ratelimit import RateLimiter, RateSpec
from bot.brokers.restbase import RestBrokerAdapter
from bot.brokers.timeparse import utc_from
from bot.core.clock import Clock
from bot.core.decimals import ZERO, to_decimal
from bot.core.enums import (
    AssetClass,
    Capability,
    OrderStatus,
    OrderType,
    Side,
    Timeframe,
    TimeInForce,
)
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.market import Bar, Quote
from bot.core.money import Money
from bot.core.orders import AccountSummary, Fill, OrderAck, OrderRequest, Position
from bot.core.secrets import Secret

__all__ = ["TradierAdapter"]

LIVE_URL, SANDBOX_URL = "https://api.tradier.com/v1", "https://sandbox.tradier.com/v1"
_EXCHANGES = {"Q": "XNAS", "N": "XNYS", "P": "ARCX", "A": "XASE", "Z": "BATS", "V": "IEXG"}
_STATUS = {
    "pending": OrderStatus.SUBMITTING,
    "open": OrderStatus.ACKNOWLEDGED,
    "partially_filled": OrderStatus.PARTIALLY_FILLED,
    "filled": OrderStatus.FILLED,
    "expired": OrderStatus.EXPIRED,
    "canceled": OrderStatus.CANCELLED,
    "pending_cancel": OrderStatus.ACKNOWLEDGED,
    "rejected": OrderStatus.REJECTED,
    "error": OrderStatus.REJECTED,
}
_TYPE = {
    OrderType.MARKET: "market",
    OrderType.LIMIT: "limit",
    OrderType.STOP: "stop",
    OrderType.STOP_LIMIT: "stop_limit",
}
_TYPE_BACK = {v: k for k, v in _TYPE.items()}
_DURATION = {TimeInForce.DAY: "day", TimeInForce.GTC: "gtc"}
_DURATION_BACK = {"day": TimeInForce.DAY, "gtc": TimeInForce.GTC}


def as_list(value: Any) -> list[dict[str, Any]]:
    """Tradier's single-object / list / "null" collapsing."""
    if value in (None, "null", ""):
        return []
    if isinstance(value, list):
        return value
    return [value]


def _parse_time(text: str) -> datetime:
    text = text.strip().replace("Z", "+00:00")
    return utc_from(datetime.fromisoformat(text))


def _map_error(status: int, body: Any, text: str) -> AdapterError | None:
    message = text[:200]
    if isinstance(body, dict):
        errors = (body.get("errors") or {}).get("error")
        if errors:
            message = "; ".join(str(e) for e in (errors if isinstance(errors, list) else [errors]))
        elif body.get("fault"):
            message = str((body["fault"] or {}).get("faultstring", message))
    if status in (401, 403):
        return AuthError(f"Tradier rejected the credentials: {message}")
    if status in (400, 404, 422):
        return OrderRejectedError(message, "404" if status == 404 else str(status))
    return None


class TradierAdapter(RestBrokerAdapter):
    name = "tradier"
    capabilities = frozenset(
        {Capability.EQUITY, Capability.ETF, Capability.SHORTING, Capability.PAPER}
    )
    max_ref_length = 64

    def __init__(
        self,
        account_id: str,
        token: Secret,
        *,
        symbols: Sequence[str] = (),
        paper: bool = True,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Clock | None = None,
        limiter: RateLimiter | None = None,
        poll_seconds: float = 1.0,
        guard_duplicates: bool = True,
    ) -> None:
        super().__init__(clock=clock, poll_seconds=poll_seconds, guard_duplicates=guard_duplicates)
        self.paper = paper
        if not paper:
            self.capabilities = self.capabilities - {Capability.PAPER}
        self.account_id = account_id
        self._token = token
        self._symbols = [s.upper() for s in symbols]
        per_second = Decimal("0.8") if paper else Decimal("1.5")  # 60/min sandbox, 120/min live
        self._rest = RestClient(
            SANDBOX_URL if paper else LIVE_URL,
            headers=lambda: {
                "Authorization": f"Bearer {token.reveal()}",
                "Accept": "application/json",
            },
            limiter=limiter
            or RateLimiter(
                {"default": RateSpec(per_second, 3), "orders": RateSpec(Decimal("0.8"), 3)}
            ),
            error_mapper=_map_error,
            transport=transport,
        )
        self._reported: dict[
            str, Decimal
        ] = {}  # order id -> executed quantity already emitted as fills

    async def aclose(self) -> None:
        self._connected = False
        await self._rest.aclose()

    def _path(self, tail: str) -> str:
        return f"/accounts/{self.account_id}{tail}"

    # ------------------------------------------------------------------ hooks
    async def _login(self) -> None:
        await self._rest.request("GET", "/user/profile")

    async def _ping(self) -> HealthStatus:
        await self._rest.request("GET", "/user/profile")
        env = "sandbox" if self.paper else "LIVE"
        return HealthStatus(
            ok=True, detail=f"{env} account {self.account_id}", checked_at=self._clock.now()
        )

    async def _account(self) -> AccountSummary:
        b = (await self._rest.request("GET", self._path("/balances")))["balances"]
        equity = to_decimal(b["total_equity"])
        cash = to_decimal(b.get("total_cash") or 0)
        margin = b.get("margin") or {}
        buying = (
            to_decimal(margin["stock_buying_power"])
            if margin.get("stock_buying_power") is not None
            else None
        )
        used = max(ZERO, to_decimal(b.get("market_value") or 0) - equity) if margin else ZERO
        return AccountSummary(
            account_id=self.account_id,
            broker=self.name,
            equity=Money(amount=equity, currency="USD"),
            cash=Money(amount=cash, currency="USD"),
            margin_used=Money(amount=used, currency="USD"),
            margin_available=Money(
                amount=max(ZERO, buying if buying is not None else cash), currency="USD"
            ),
            buying_power=Money(amount=buying, currency="USD") if buying is not None else None,
            as_of=self._clock.now(),
        )

    async def _positions(self) -> list[Position]:
        body = await self._rest.request("GET", self._path("/positions"))
        out: list[Position] = []
        for row in as_list(
            (body.get("positions") or {}).get("position")
            if isinstance(body.get("positions"), dict)
            else None
        ):
            qty = to_decimal(row["quantity"])
            spec = self._spec_for_symbol(str(row["symbol"]))
            if qty == 0:
                continue
            if spec is None:
                raise AdapterError(
                    f"position in {row['symbol']} is not in the instrument master; pass it in symbols=[...]"
                )
            out.append(
                Position(
                    instrument=spec.instrument,
                    quantity=qty,
                    avg_price=abs(to_decimal(row["cost_basis"]) / qty),
                    broker=self.name,
                    account_id=self.account_id,
                    updated_at=self._clock.now(),
                )
            )
        return out

    def _spec_for_symbol(self, symbol: str) -> InstrumentSpec | None:
        return next(
            (s for s in self._specs.values() if s.instrument.symbol == symbol.upper()), None
        )

    def _to_order(self, row: dict[str, Any]) -> BrokerOrder:
        status = _STATUS.get(str(row["status"]), OrderStatus.UNKNOWN)
        qty = to_decimal(row["quantity"])
        filled = to_decimal(row.get("exec_quantity") or 0)
        if status is OrderStatus.ACKNOWLEDGED and filled > 0:
            status = OrderStatus.PARTIALLY_FILLED
        spec = self._spec_for_symbol(str(row["symbol"]))
        key = spec.key if spec else f"UNKNOWN:{row['symbol']}"
        side = Side.BUY if str(row["side"]).startswith("buy") else Side.SELL
        otype = _TYPE_BACK.get(str(row["type"]), OrderType.LIMIT)
        tag = row.get("tag")
        when = row.get("transaction_date") or row.get("create_date")
        return BrokerOrder(
            client_order_id=str(tag) if tag else None,
            client_ref=str(tag) if tag else None,
            broker_order_id=str(row["id"]),
            status=status,
            instrument_key=key,
            side=side,
            order_type=otype,
            quantity=qty,
            filled_quantity=min(filled, qty),
            avg_fill_price=to_decimal(row["avg_fill_price"])
            if filled > 0 and row.get("avg_fill_price")
            else None,
            limit_price=to_decimal(row["price"]) if row.get("price") not in (None, "") else None,
            stop_price=to_decimal(row["stop_price"])
            if row.get("stop_price") not in (None, "")
            else None,
            time_in_force=_DURATION_BACK.get(str(row.get("duration"))),
            updated_at=_parse_time(str(when)) if when else self._clock.now(),
            raw_status=str(row["status"]),
        )

    async def _all_orders(self) -> list[dict[str, Any]]:
        body = await self._rest.request(
            "GET", self._path("/orders"), params={"includeTags": "true", "limit": "1000"}
        )
        orders = body.get("orders")
        return as_list(orders.get("order") if isinstance(orders, dict) else None)

    async def _open_orders(self) -> list[BrokerOrder]:
        open_states = {
            OrderStatus.SUBMITTING,
            OrderStatus.ACKNOWLEDGED,
            OrderStatus.PARTIALLY_FILLED,
        }
        mapped = [self._to_order(r) for r in await self._all_orders()]
        return [o for o in mapped if o.status in open_states]

    async def _order_by_ref(self, ref: str) -> BrokerOrder | None:
        for row in await self._all_orders():
            if str(row.get("tag") or "") == ref:
                return self._to_order(row)
        return None

    async def _side_for(self, req: OrderRequest) -> str:
        positions = {p.instrument.symbol: p.quantity for p in await self._positions()}
        held = positions.get(req.instrument.symbol, ZERO)
        if req.side is Side.BUY:
            return "buy_to_cover" if held < 0 else "buy"
        return "sell" if held > 0 else "sell_short"

    def _validate(self, req: OrderRequest) -> None:
        if req.order_type not in _TYPE:
            raise OrderRejectedError(
                f"Tradier has no {req.order_type.value} order here", "UNSUPPORTED"
            )
        if req.time_in_force not in _DURATION:
            raise OrderRejectedError(
                f"time in force {req.time_in_force.value} is not mapped", "UNSUPPORTED"
            )
        if req.quantity != req.quantity.to_integral_value():
            raise OrderRejectedError("Tradier equity orders need whole shares", "FRACTIONAL")
        if self._spec_for_symbol(req.instrument.symbol) is None:
            raise OrderRejectedError(
                f"{req.instrument.symbol} is not in the instrument master", "UNKNOWN"
            )

    async def _place(self, req: OrderRequest, ref: str) -> OrderAck:
        form: dict[str, str] = {
            "class": "equity",
            "symbol": req.instrument.symbol,
            "side": await self._side_for(req),
            "quantity": str(int(req.quantity)),
            "type": _TYPE[req.order_type],
            "duration": _DURATION[req.time_in_force],
            "tag": ref,
        }
        if req.limit_price is not None:
            form["price"] = format(req.limit_price, "f")
        if req.stop_price is not None:
            form["stop"] = format(req.stop_price, "f")
        body = await self._rest.request(
            "POST", self._path("/orders"), data=form, endpoint="orders", mutating=True
        )
        order = body["order"]
        if str(order.get("status")) != "ok":
            raise OrderRejectedError(f"Tradier answered {order.get('status')}", "NOT_OK")
        return OrderAck(
            client_order_id=req.client_order_id,
            broker_order_id=str(order["id"]),
            status=OrderStatus.ACKNOWLEDGED,
            received_at=self._clock.now(),
        )

    async def _modify(self, broker_order_id: str, changes: OrderChanges) -> OrderAck:
        form: dict[str, str] = {}
        if changes.limit_price is not None:
            form["price"] = format(changes.limit_price, "f")
        if changes.stop_price is not None:
            form["stop"] = format(changes.stop_price, "f")
        if changes.order_type is not None:
            form["type"] = _TYPE[changes.order_type]
        if changes.time_in_force is not None:
            form["duration"] = _DURATION[changes.time_in_force]
        if changes.quantity is not None:
            raise OrderRejectedError(
                "Tradier cannot change the quantity of a working order", "UNSUPPORTED"
            )
        if not form:
            raise OrderRejectedError("nothing to modify", "EMPTY")
        body = await self._rest.request(
            "PUT",
            self._path(f"/orders/{broker_order_id}"),
            data=form,
            endpoint="orders",
            mutating=True,
        )
        return OrderAck(
            client_order_id="",
            broker_order_id=str(body["order"]["id"]),
            status=OrderStatus.ACKNOWLEDGED,
            received_at=self._clock.now(),
        )

    async def _cancel(self, broker_order_id: str) -> None:
        await self._rest.request(
            "DELETE", self._path(f"/orders/{broker_order_id}"), endpoint="orders", mutating=True
        )

    # ------------------------------------------------------------------ derived fills
    async def _fills(self, since: datetime) -> list[Fill]:
        out: list[Fill] = []
        for row in await self._all_orders():
            filled = to_decimal(row.get("exec_quantity") or 0)
            oid = str(row["id"])
            prior = self._reported.get(oid, ZERO)
            if filled <= prior:
                continue
            spec = self._spec_for_symbol(str(row["symbol"]))
            if spec is None:
                continue
            avg = (
                to_decimal(row["avg_fill_price"])
                if row.get("avg_fill_price")
                else to_decimal(row["last_fill_price"])
            )
            last_px = to_decimal(row.get("last_fill_price") or avg)
            delta = filled - prior
            # price of the new slice: from the cumulative average when we know the previous one
            price = (
                last_px
                if prior == 0 or delta == to_decimal(row.get("last_fill_quantity") or delta)
                else avg
            )
            when = row.get("transaction_date") or row.get("create_date")
            out.append(
                Fill(
                    fill_id=f"{oid}-{prior}-{filled}",
                    broker=self.name,
                    client_order_id=str(row["tag"]) if row.get("tag") else None,
                    broker_order_id=oid,
                    instrument_key=spec.key,
                    side=Side.BUY if str(row["side"]).startswith("buy") else Side.SELL,
                    quantity=delta,
                    price=price,
                    exchange_ts=_parse_time(str(when)) if when else self._clock.now(),
                    receive_ts=self._clock.now(),
                )
            )
        for fill in out:
            assert fill.broker_order_id is not None
            self._reported[fill.broker_order_id] = (
                self._reported.get(fill.broker_order_id, ZERO) + fill.quantity
            )
        return out

    # ------------------------------------------------------------------ data
    async def _quotes(self, instruments: Sequence[Instrument]) -> list[Quote]:
        symbols = ",".join(i.symbol for i in instruments)
        body = await self._rest.request("GET", "/markets/quotes", params={"symbols": symbols})
        quotes = body.get("quotes") or {}
        out: list[Quote] = []
        now = self._clock.now()
        by_symbol = {i.symbol: i for i in instruments}
        for q in as_list(quotes.get("quote")):
            inst = by_symbol.get(str(q["symbol"]))
            if inst is None:
                continue
            stamp = q.get("trade_date") or q.get("bid_date")
            out.append(
                Quote(
                    instrument_key=inst.key,
                    bid=to_decimal(q["bid"]) if q.get("bid") is not None else None,
                    ask=to_decimal(q["ask"]) if q.get("ask") is not None else None,
                    last=to_decimal(q["last"]) if q.get("last") is not None else None,
                    bid_size=to_decimal(q["bidsize"]) if q.get("bidsize") is not None else None,
                    ask_size=to_decimal(q["asksize"]) if q.get("asksize") is not None else None,
                    exchange_ts=datetime.fromtimestamp(int(stamp) / 1000, UTC) if stamp else now,
                    receive_ts=now,
                )
            )
        return out

    async def _bars(
        self, inst: Instrument, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        interval = {Timeframe.D1: "daily", Timeframe.W1: "weekly", Timeframe.MN1: "monthly"}.get(tf)
        if interval is None:
            raise AdapterError(
                f"Tradier history here covers daily/weekly/monthly bars, not {tf.value}"
            )
        body = await self._rest.request(
            "GET",
            "/markets/history",
            params={
                "symbol": inst.symbol,
                "interval": interval,
                "start": start.date().isoformat(),
                "end": end.date().isoformat(),
            },
        )
        history = body.get("history")
        days = as_list(history.get("day") if isinstance(history, dict) else None)
        now = self._clock.now()
        out: list[Bar] = []
        for d in days:
            day = date.fromisoformat(str(d["date"]))
            opened = datetime(
                day.year, day.month, day.day, 14, 30, tzinfo=UTC
            )  # 09:30 New York (EST/EDT blur)
            out.append(
                Bar(
                    instrument_key=inst.key,
                    timeframe=tf,
                    open=to_decimal(d["open"]),
                    high=to_decimal(d["high"]),
                    low=to_decimal(d["low"]),
                    close=to_decimal(d["close"]),
                    volume=to_decimal(d.get("volume") or 0),
                    exchange_ts=opened,
                    receive_ts=now,
                )
            )
        return out

    async def _master(self) -> list[InstrumentSpec]:
        """Tradier has no instrument master: the symbols you trade are validated against live quotes."""
        if not self._symbols:
            return []
        today = self._clock.now().date()
        body = await self._rest.request(
            "GET", "/markets/quotes", params={"symbols": ",".join(self._symbols)}
        )
        quotes = body.get("quotes") or {}
        shortable = await self._easy_to_borrow()
        specs: list[InstrumentSpec] = []
        for q in as_list(quotes.get("quote")):
            mic = _EXCHANGES.get(str(q.get("exchange", "")))
            if mic is None or q.get("type") not in ("stock", "etf"):
                continue
            klass = AssetClass.ETF if q.get("type") == "etf" else AssetClass.EQUITY
            inst = Instrument(
                symbol=str(q["symbol"]), exchange=mic, asset_class=klass, currency="USD"
            )
            specs.append(
                InstrumentSpec(
                    instrument=inst,
                    lot_size=Decimal(1),
                    allows_short=str(q["symbol"]) in shortable,
                    as_of=today,
                    source=self.name,
                )
            )
        return specs

    async def _easy_to_borrow(self) -> set[str]:
        try:
            body = await self._rest.request("GET", "/markets/etb")
        except AdapterError:
            return set()  # unknown: shorting stays off
        sec = body.get("securities")
        return {
            str(r["symbol"])
            for r in as_list(sec.get("security") if isinstance(sec, dict) else None)
        }


_ = timedelta
