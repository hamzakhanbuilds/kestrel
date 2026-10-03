"""Charles Schwab Trader API adapter (US equities/ETFs).

Docs status 2026-10-02: the Schwab developer portal is behind a login (HTTP 403 to us), so the specification itself could NOT be
read.  Only schwab-py's public documentation was readable, which confirms: the order status vocabulary (AWAITING_PARENT_ORDER,
AWAITING_CONDITION, AWAITING_STOP_CONDITION, AWAITING_MANUAL_REVIEW, ACCEPTED, AWAITING_UR_OUT, PENDING_ACTIVATION, QUEUED, WORKING,
REJECTED, PENDING_CANCEL, CANCELED, PENDING_REPLACE, REPLACED, FILLED, EXPIRED, NEW, AWAITING_RELEASE_TIME,
PENDING_ACKNOWLEDGEMENT, PENDING_RECALL, UNKNOWN); that order creation **returns no JSON** (the order id comes from the response's
``Location`` header); that ``get_orders_for_account`` takes entered-time bounds and status filters; that the refresh token has a
seven-day term and may expire sooner; that positions come with the account (``fields=positions``); and that quotes and price
history exist.  **Everything else here is from the adapter author's memory of the API and UNVERIFIED** (docs/brokers/schwab.md):
paths, the order JSON, response shapes, rate limits.

Schwab orders carry **no client reference**, so, like Kotak Neo, the adapter keeps a write-ahead state file of every send
(``bot.brokers.refstate``) and resolves a lost acknowledgement by matching the order list on symbol, side, quantity, type, price and
entered time; ambiguity fails closed.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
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
from bot.brokers.ratelimit import RateLimiter, RateSpec
from bot.brokers.refstate import RefState, SentOrder
from bot.brokers.restbase import RestBrokerAdapter
from bot.brokers.timeparse import utc_from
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

__all__ = ["SchwabAdapter"]

API_URL = "https://api.schwabapi.com"
SETTLE_WINDOW = timedelta(seconds=30)
_TYPE = {
    OrderType.MARKET: "MARKET",
    OrderType.LIMIT: "LIMIT",
    OrderType.STOP: "STOP",
    OrderType.STOP_LIMIT: "STOP_LIMIT",
}
_TYPE_BACK = {v: k for k, v in _TYPE.items()}
_DURATION = {
    TimeInForce.DAY: "DAY",
    TimeInForce.GTC: "GOOD_TILL_CANCEL",
    TimeInForce.FOK: "FILL_OR_KILL",
}
_DURATION_BACK = {v: k for k, v in _DURATION.items()}
_WORKING = {
    "ACCEPTED",
    "WORKING",
    "QUEUED",
    "PENDING_ACTIVATION",
    "PENDING_CANCEL",
    "PENDING_REPLACE",
    "AWAITING_STOP_CONDITION",
    "AWAITING_CONDITION",
    "AWAITING_RELEASE_TIME",
}
_INTERIM = {"NEW", "PENDING_ACKNOWLEDGEMENT", "AWAITING_UR_OUT"}
_HISTORY = {
    Timeframe.M1: ("day", "minute", 1),
    Timeframe.M5: ("day", "minute", 5),
    Timeframe.M15: ("day", "minute", 15),
    Timeframe.M30: ("day", "minute", 30),
    Timeframe.D1: ("year", "daily", 1),
    Timeframe.W1: ("year", "weekly", 1),
}


def status_for(raw: str, filled: Decimal) -> OrderStatus:
    s = raw.strip().upper()
    if s == "FILLED":
        return OrderStatus.FILLED
    if s in ("CANCELED", "EXPIRED", "REPLACED"):
        return OrderStatus.CANCELLED
    if s == "REJECTED":
        return OrderStatus.REJECTED
    if s in _INTERIM:
        return OrderStatus.SUBMITTING
    if s in _WORKING:
        return OrderStatus.PARTIALLY_FILLED if filled > 0 else OrderStatus.ACKNOWLEDGED
    return OrderStatus.UNKNOWN  # AWAITING_MANUAL_REVIEW, PENDING_RECALL, UNKNOWN, anything new


def order_id_from_location(location: str | None) -> str | None:
    if not location:
        return None
    tail = location.rstrip("/").rsplit("/", 1)[-1]
    return tail if tail.isdigit() else None


def parse_time(value: str) -> datetime:
    text = value.replace("Z", "+00:00")
    if len(text) > 5 and text[-5] in "+-" and text[-3] != ":":  # +0000 -> +00:00
        text = f"{text[:-2]}:{text[-2:]}"
    return utc_from(datetime.fromisoformat(text))


class SchwabAdapter(RestBrokerAdapter):
    name = "schwab"
    capabilities = frozenset({Capability.EQUITY, Capability.ETF, Capability.SHORTING})
    paper = False  # Schwab has no paper environment: the PaperBroker is the paper mode
    max_ref_length = 40  # the reference is local only

    def __init__(
        self,
        access_token: Secret,
        *,
        token_expires_at: datetime,
        refresh_token_expires_at: datetime | None = None,
        symbols: Mapping[str, str],
        state_file: Path,
        account_number: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Clock | None = None,
        limiter: RateLimiter | None = None,
        poll_seconds: float = 3.0,
        guard_duplicates: bool = True,
    ) -> None:
        super().__init__(clock=clock, poll_seconds=poll_seconds, guard_duplicates=guard_duplicates)
        self._token, self._expires, self._refresh_expires = (
            access_token,
            token_expires_at,
            refresh_token_expires_at,
        )
        self._symbols = dict(symbols)  # symbol -> MIC, e.g. {"AAPL": "XNAS"}
        self._wanted_account = account_number
        self._hash: str | None = None
        self._number: str | None = None
        self._state = RefState(state_file)
        shared = limiter or RateLimiter(
            {"default": RateSpec(Decimal("1.5"), 5), "orders": RateSpec(Decimal("1.5"), 3)}
        )
        self._rest = RestClient(
            API_URL,
            headers=lambda: {
                "Authorization": f"Bearer {self._token.reveal()}",
                "Accept": "application/json",
            },
            limiter=shared,
            error_mapper=self._map_error,
            transport=transport,
        )

    # ------------------------------------------------------------------ plumbing
    @staticmethod
    def _map_error(status: int, body: Any, text: str) -> AdapterError | None:
        message = text[:200]
        if isinstance(body, dict):
            errors = body.get("errors")
            message = str(
                body.get("message") or (errors[0].get("detail") if errors else None) or message
            )
        if status in (401, 403):
            return AuthError(f"Schwab rejected the token: {message}")
        if status in (400, 404, 422):
            return OrderRejectedError(message, str(status))
        return None

    def update_token(
        self, access_token: Secret, expires_at: datetime, refresh_expires_at: datetime | None = None
    ) -> None:
        """Called by the runner's OAuth refresh job (access tokens last ~30 minutes)."""
        self._token, self._expires = access_token, expires_at
        if refresh_expires_at is not None:
            self._refresh_expires = refresh_expires_at

    @property
    def session_expires_at(self) -> datetime:
        """When a human must log in again: the refresh token's end (the access token is refreshed by the runner)."""
        return self._refresh_expires or self._expires

    async def aclose(self) -> None:
        self._connected = False
        await self._rest.aclose()

    async def _call(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        params: dict[str, Any] | None = None,
        endpoint: str = "default",
        mutating: bool = False,
        with_headers: bool = False,
    ) -> Any:
        if self._clock.now() >= self._expires:
            raise AuthError("the Schwab access token has expired: refresh it (update_token)")
        return await self._rest.request(
            method,
            path,
            json_body=body,
            params=params,
            endpoint=endpoint,
            mutating=mutating,
            with_headers=with_headers,
        )

    def _acct(self) -> tuple[str, str]:
        if self._hash is None or self._number is None:
            raise TransientError("schwab adapter has no account selected")
        return self._hash, self._number

    # ------------------------------------------------------------------ session / account
    async def _login(self) -> None:
        rows = await self._call("GET", "/trader/v1/accounts/accountNumbers")
        if not rows:
            raise AuthError("no Schwab accounts are linked to this token")
        if self._wanted_account is None and len(rows) > 1:
            raise AuthError(
                f"{len(rows)} Schwab accounts are linked: pass account_number= to choose one"
            )
        chosen = (
            next((r for r in rows if r["accountNumber"] == self._wanted_account), None)
            if self._wanted_account
            else rows[0]
        )
        if chosen is None:
            raise AuthError(f"Schwab account {self._wanted_account} is not linked to this token")
        self._hash, self._number = str(chosen["hashValue"]), str(chosen["accountNumber"])

    async def _ping(self) -> HealthStatus:
        await self._call("GET", "/trader/v1/accounts/accountNumbers")
        left = self.session_expires_at - self._clock.now()
        note = (
            f"; refresh token ends in {int(left.total_seconds() // 3600)} h"
            if self._refresh_expires
            else ""
        )
        return HealthStatus(
            ok=True,
            detail=f"Schwab session valid{note}",
            checked_at=self._clock.now(),
            session_expires_at=self.session_expires_at,
        )

    async def _account_doc(self, *, positions: bool = False) -> dict[str, Any]:
        account_hash, _ = self._acct()
        params = {"fields": "positions"} if positions else None
        res = await self._call("GET", f"/trader/v1/accounts/{account_hash}", params=params)
        return res["securitiesAccount"]

    async def _account(self) -> AccountSummary:
        d = (await self._account_doc())["currentBalances"]
        equity = to_decimal(d["liquidationValue"])
        available = to_decimal(d.get("availableFunds") or d.get("cashBalance") or 0)
        return AccountSummary(
            account_id=self._acct()[1],
            broker=self.name,
            equity=Money(amount=equity, currency="USD"),
            cash=Money(amount=to_decimal(d.get("cashBalance") or 0), currency="USD"),
            margin_used=Money(amount=max(ZERO, equity - available), currency="USD"),
            margin_available=Money(amount=max(ZERO, available), currency="USD"),
            as_of=self._clock.now(),
        )

    # ------------------------------------------------------------------ instruments
    async def _master(self) -> list[InstrumentSpec]:
        today = self._clock.now().date()
        return [
            InstrumentSpec(
                instrument=Instrument(
                    symbol=sym, exchange=mic, asset_class=AssetClass.EQUITY, currency="USD"
                ),
                tokens={"schwab": sym},
                allows_short=True,
                as_of=today,
                source=self.name,
            )
            for sym, mic in self._symbols.items()
        ]

    def _spec_for_symbol(self, symbol: str) -> InstrumentSpec | None:
        return next((s for s in self._specs.values() if s.instrument.symbol == symbol), None)

    # ------------------------------------------------------------------ positions / orders
    async def _positions(self) -> list[Position]:
        _, number = self._acct()
        out: list[Position] = []
        for r in (await self._account_doc(positions=True)).get("positions") or []:
            net = to_decimal(r.get("longQuantity") or 0) - to_decimal(r.get("shortQuantity") or 0)
            if net == 0:
                continue
            spec = self._spec_for_symbol(str(r["instrument"]["symbol"]))
            if spec is None:
                raise AdapterError(
                    f"position in {r['instrument']['symbol']} is not in the configured symbols"
                )
            qty = to_decimal(r.get("longQuantity") or 0) or to_decimal(r.get("shortQuantity") or 0)
            out.append(
                Position(
                    instrument=spec.instrument,
                    quantity=net,
                    avg_price=to_decimal(r.get("averagePrice") or 0),
                    mark_price=to_decimal(r["marketValue"]) / qty
                    if r.get("marketValue") and qty
                    else None,
                    product=ProductType.MARGIN,
                    broker=self.name,
                    account_id=number,
                    updated_at=self._clock.now(),
                )
            )
        return out

    @staticmethod
    def _executions(r: dict[str, Any]) -> list[tuple[str, Decimal, Decimal, datetime]]:
        """(fill id, quantity, price, time) for every execution leg of an order row."""
        out = []
        legs = [
            leg
            for act in r.get("orderActivityCollection") or []
            if str(act.get("executionType", "FILL")).upper() == "FILL"
            for leg in act.get("executionLegs") or []
        ]
        for i, leg in enumerate(sorted(legs, key=lambda x: str(x.get("time", "")))):
            out.append(
                (
                    f"{r['orderId']}:{i}",
                    to_decimal(leg["quantity"]),
                    to_decimal(leg["price"]),
                    parse_time(str(leg["time"])),
                )
            )
        return out

    def _to_order(self, r: dict[str, Any], ref: str | None) -> BrokerOrder:
        leg = (r.get("orderLegCollection") or [{}])[0]
        qty = to_decimal(r.get("quantity") or leg.get("quantity") or 0)
        execs = self._executions(r)
        filled = (
            to_decimal(r["filledQuantity"])
            if r.get("filledQuantity") is not None
            else sum((e[1] for e in execs), ZERO)
        )
        cost = sum((e[1] * e[2] for e in execs), ZERO)
        otype = _TYPE_BACK.get(str(r.get("orderType")), OrderType.LIMIT)
        spec = self._spec_for_symbol(str(leg.get("instrument", {}).get("symbol", "")))
        raw = str(r.get("status", ""))
        return BrokerOrder(
            client_order_id=ref,
            client_ref=ref,
            broker_order_id=str(r["orderId"]),
            status=status_for(raw, filled),
            instrument_key=spec.key
            if spec
            else f"UNKNOWN:{leg.get('instrument', {}).get('symbol')}",
            side=Side.BUY if str(leg.get("instruction", "")).startswith("BUY") else Side.SELL,
            order_type=otype,
            quantity=qty,
            filled_quantity=min(filled, qty),
            avg_fill_price=cost / sum((e[1] for e in execs), ZERO) if execs else None,
            limit_price=to_decimal(r["price"])
            if r.get("price") is not None and otype in (OrderType.LIMIT, OrderType.STOP_LIMIT)
            else None,
            stop_price=to_decimal(r["stopPrice"]) if r.get("stopPrice") is not None else None,
            time_in_force=_DURATION_BACK.get(str(r.get("duration")), TimeInForce.DAY),
            reject_reason=str(r["statusDescription"])
            if raw.upper() == "REJECTED" and r.get("statusDescription")
            else None,
            updated_at=parse_time(str(r["enteredTime"]))
            if r.get("enteredTime")
            else self._clock.now(),
            raw_status=raw,
        )

    async def _orders_today(self) -> list[dict[str, Any]]:
        account_hash, _ = self._acct()
        start = self._clock.now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(
            days=1
        )
        params = {
            "fromEnteredTime": start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "toEnteredTime": (self._clock.now() + timedelta(days=1)).strftime(
                "%Y-%m-%dT%H:%M:%S.000Z"
            ),
        }
        return (
            await self._call("GET", f"/trader/v1/accounts/{account_hash}/orders", params=params)
        ) or []

    async def _open_orders(self) -> list[BrokerOrder]:
        live = {OrderStatus.SUBMITTING, OrderStatus.ACKNOWLEDGED, OrderStatus.PARTIALLY_FILLED}
        orders = [
            self._to_order(r, self._state.ref_for(str(r["orderId"])))
            for r in await self._orders_today()
        ]
        return [o for o in orders if o.status in live]

    @staticmethod
    def _same_order(r: dict[str, Any], sent: SentOrder) -> bool:
        leg = (r.get("orderLegCollection") or [{}])[0]
        price = to_decimal(r["price"]) if r.get("price") is not None else ZERO
        return (
            str(leg.get("instrument", {}).get("symbol")) == sent.instrument
            and str(leg.get("instruction", "")) == sent.side
            and to_decimal(r.get("quantity") or leg.get("quantity") or 0)
            == to_decimal(sent.quantity)
            and str(r.get("orderType")) == sent.order_type
            and (sent.order_type == "MARKET" or price == to_decimal(sent.price))
        )

    async def _order_by_ref(self, ref: str) -> BrokerOrder | None:
        sent = self._state.entries.get(ref)
        if sent is None:
            return None  # this adapter never attempted it
        book = await self._orders_today()
        if sent.order_no is not None:
            row = next((r for r in book if str(r["orderId"]) == sent.order_no), None)
            if row is None:
                raise AmbiguousError(
                    f"order {sent.order_no} is acknowledged but not in the order list yet"
                )
            return self._to_order(row, ref)
        claimed, since = self._state.claimed(), sent.sent_time - timedelta(seconds=5)
        matches = []
        for r in book:
            if str(r["orderId"]) in claimed or not self._same_order(r, sent):
                continue
            try:
                entered = parse_time(str(r["enteredTime"]))
            except (KeyError, ValueError) as exc:
                raise AmbiguousError(
                    "cannot read an order time to match the unacknowledged send"
                ) from exc
            if entered >= since:
                matches.append(r)
        if len(matches) == 1:
            self._state.bind(ref, str(matches[0]["orderId"]))
            return self._to_order(matches[0], ref)
        if len(matches) > 1:
            raise AmbiguousError(
                f"{len(matches)} identical orders could be the unacknowledged send {ref}"
            )
        if self._clock.now() - sent.sent_time < SETTLE_WINDOW:
            raise AmbiguousError(
                f"send {ref} is not in the order list yet; waiting for it to settle"
            )
        return None

    async def _instruction(self, req: OrderRequest) -> str:
        held = {p.instrument.symbol: p.quantity for p in await self._positions()}.get(
            req.instrument.symbol, ZERO
        )
        if req.side is Side.BUY:
            return "BUY_TO_COVER" if held < 0 else "BUY"
        return "SELL" if held > 0 else "SELL_SHORT"

    def _validate(self, req: OrderRequest) -> None:
        if req.order_type not in _TYPE or req.time_in_force not in _DURATION:
            raise OrderRejectedError(
                "order shape not mapped for Schwab (market/limit/stop/stop-limit; DAY/GTC/FOK)",
                "UNSUPPORTED",
            )
        if req.quantity != req.quantity.to_integral_value():
            raise OrderRejectedError("Schwab equity orders here need whole shares", "FRACTIONAL")
        if req.instrument.symbol not in self._symbols:
            raise OrderRejectedError(
                f"{req.instrument.symbol} is not in the configured symbols", "UNKNOWN"
            )

    def _body(self, req: OrderRequest, instruction: str) -> dict[str, Any]:
        body: dict[str, Any] = {
            "session": "NORMAL",
            "duration": _DURATION[req.time_in_force],
            "orderType": _TYPE[req.order_type],
            "orderStrategyType": "SINGLE",
            "orderLegCollection": [
                {
                    "instruction": instruction,
                    "quantity": int(req.quantity),
                    "instrument": {"symbol": req.instrument.symbol, "assetType": "EQUITY"},
                }
            ],
        }
        if req.limit_price is not None:
            body["price"] = format(req.limit_price, "f")
        if req.stop_price is not None:
            body["stopPrice"] = format(req.stop_price, "f")
        return body

    async def _place(self, req: OrderRequest, ref: str) -> OrderAck:
        account_hash, _ = self._acct()
        instruction = await self._instruction(req)
        body = self._body(req, instruction)
        self._state.prune(self._clock.now())
        self._state.record(  # write-ahead: persisted before the request leaves
            ref,
            SentOrder(
                req.instrument.symbol,
                instruction,
                str(int(req.quantity)),
                body["orderType"],
                body.get("price", "0"),
                self._clock.now().isoformat(),
            ),
        )
        try:
            _, headers = await self._call(
                "POST",
                f"/trader/v1/accounts/{account_hash}/orders",
                body=body,
                endpoint="orders",
                mutating=True,
                with_headers=True,
            )
        except (OrderRejectedError, AuthError, RateLimitError, TransientError):
            self._state.forget(ref)  # a definite "not placed"
            raise
        order_id = order_id_from_location(
            {k.lower(): v for k, v in headers.items()}.get("location")
        )
        if order_id is None:
            raise AmbiguousError(
                "Schwab accepted the order without a readable Location header: the order may exist"
            )
        self._state.bind(ref, order_id)
        return OrderAck(
            client_order_id=req.client_order_id,
            broker_order_id=order_id,
            status=OrderStatus.ACKNOWLEDGED,
            received_at=self._clock.now(),
        )

    async def _modify(self, broker_order_id: str, changes: OrderChanges) -> OrderAck:
        """A replace creates a NEW order id; the write-ahead entry follows it."""
        account_hash, _ = self._acct()
        row = next(
            (r for r in await self._orders_today() if str(r["orderId"]) == broker_order_id), None
        )
        if row is None:
            raise OrderRejectedError("order not found", "404")
        body = {
            k: v
            for k, v in row.items()
            if v is not None
            and k
            in (
                "session",
                "duration",
                "orderType",
                "orderStrategyType",
                "orderLegCollection",
                "price",
                "stopPrice",
            )
        }
        leg = dict(body["orderLegCollection"][0])
        if changes.quantity is not None:
            leg["quantity"] = int(changes.quantity)
        body["orderLegCollection"] = [
            {k: leg[k] for k in ("instruction", "quantity", "instrument")}
        ]
        if changes.limit_price is not None:
            body["price"] = format(changes.limit_price, "f")
        if changes.stop_price is not None:
            body["stopPrice"] = format(changes.stop_price, "f")
        _, headers = await self._call(
            "PUT",
            f"/trader/v1/accounts/{account_hash}/orders/{broker_order_id}",
            body=body,
            endpoint="orders",
            mutating=True,
            with_headers=True,
        )
        new_id = (
            order_id_from_location({k.lower(): v for k, v in headers.items()}.get("location"))
            or broker_order_id
        )
        ref = self._state.ref_for(broker_order_id)
        if ref is not None:
            self._state.bind(ref, new_id)
        return OrderAck(
            client_order_id="",
            broker_order_id=new_id,
            status=OrderStatus.ACKNOWLEDGED,
            received_at=self._clock.now(),
        )

    async def _cancel(self, broker_order_id: str) -> None:
        account_hash, _ = self._acct()
        await self._call(
            "DELETE",
            f"/trader/v1/accounts/{account_hash}/orders/{broker_order_id}",
            endpoint="orders",
            mutating=True,
        )

    async def _fills(self, since: datetime) -> list[Fill]:
        out: list[Fill] = []
        for r in await self._orders_today():
            ref = self._state.ref_for(str(r["orderId"]))
            order = self._to_order(r, ref)
            spec = self._spec_for_symbol(
                str(
                    (r.get("orderLegCollection") or [{}])[0].get("instrument", {}).get("symbol", "")
                )
            )
            if spec is None:
                continue
            for fill_id, qty, price, when in self._executions(r):
                if when < since:
                    continue
                out.append(
                    Fill(
                        fill_id=fill_id,
                        broker=self.name,
                        client_order_id=ref,
                        broker_order_id=str(r["orderId"]),
                        instrument_key=spec.key,
                        side=order.side,
                        quantity=qty,
                        price=price,
                        exchange_ts=when,
                        receive_ts=self._clock.now(),
                    )
                )
        return out

    # ------------------------------------------------------------------ data
    async def _quotes(self, instruments: Sequence[Instrument]) -> list[Quote]:
        symbols = [i.symbol for i in instruments if i.symbol in self._symbols]
        if not symbols:
            return []
        res = await self._call(
            "GET", "/marketdata/v1/quotes", params={"symbols": ",".join(symbols), "fields": "quote"}
        )
        now, out = self._clock.now(), []
        for symbol, doc in res.items():
            spec, q = self._spec_for_symbol(symbol), (doc or {}).get("quote") or {}
            if spec is None or not q.get("bidPrice") or not q.get("askPrice"):
                continue
            out.append(
                Quote(
                    instrument_key=spec.key,
                    bid=to_decimal(q["bidPrice"]),
                    ask=to_decimal(q["askPrice"]),
                    last=to_decimal(q["lastPrice"]) if q.get("lastPrice") is not None else None,
                    bid_size=to_decimal(q["bidSize"]) if q.get("bidSize") is not None else None,
                    ask_size=to_decimal(q["askSize"]) if q.get("askSize") is not None else None,
                    exchange_ts=datetime.fromtimestamp(int(q["quoteTime"]) / 1000, UTC)
                    if q.get("quoteTime")
                    else now,
                    receive_ts=now,
                )
            )
        return out

    async def _bars(
        self, inst: Instrument, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        spec = _HISTORY.get(tf)
        if spec is None:
            raise AdapterError(f"Schwab price history does not offer {tf.value} bars here")
        period_type, freq_type, freq = spec
        res = await self._call(
            "GET",
            "/marketdata/v1/pricehistory",
            params={
                "symbol": inst.symbol,
                "periodType": period_type,
                "frequencyType": freq_type,
                "frequency": freq,
                "startDate": int(start.timestamp() * 1000),
                "endDate": int(end.timestamp() * 1000),
                "needExtendedHoursData": "false",
            },
        )
        now = self._clock.now()
        return [
            Bar(
                instrument_key=inst.key,
                timeframe=tf,
                open=to_decimal(c["open"]),
                high=to_decimal(c["high"]),
                low=to_decimal(c["low"]),
                close=to_decimal(c["close"]),
                volume=to_decimal(c.get("volume") or 0),
                exchange_ts=datetime.fromtimestamp(int(c["datetime"]) / 1000, UTC),
                receive_ts=now,
            )
            for c in res.get("candles") or []
        ]
