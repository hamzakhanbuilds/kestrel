"""Kotak Neo Trade API adapter (India: NSE/BSE cash, NSE F&O).

Docs read 2026-10-02 (github.com/Kotak-Neo/Kotak-Neo docs: authentication, trading-apis, order-report-apis,
static-ip-whitelisting, portfolio-and-funds-apis/{positions,limits}, market-data-apis/{instruments,quotes,historical-data}).
Confirmed there: login is TOTP (``tradeApiLogin``) then MPIN (``tradeApiValidate``) and yields a trade ``token``, ``sid`` and the
``baseUrl`` for every later call (the customer logs in; we are handed the result); headers ``Sid``, ``Auth``,
``neo-fin-key: neotradeapi``; every order/report body is ONE form field ``jData`` holding stringified JSON;
``POST /quick/order/rule/ms/place`` (fields ``ts tt qt pr pt tp pc es rt am dq mp pf``), ``POST /quick/order/vr/modify``,
``POST /quick/order/cancel``; ``GET /quick/user/{orders,trades,positions}``, ``POST /quick/user/limits``; success is
``{"stat":"Ok","nOrdNo":...}``, failure ``{"stat":"Not_Ok","emsg":...,"stCode":...}``; **10 orders/second**; static IP only for
order calls (2 IPs, change once per 7 days, new session after a change); the exchange algo id is appended by Kotak; market
orders become protected limit orders; **bracket and cover orders were discontinued 2026-04-01**; scrip master via
``/script-details/1.0/masterscrip/file-paths`` (NSE F&O expiry = epoch + 315511200); quotes and history take the plain API
token in ``Authorization``.

**The REST docs list no client tag / reference field for orders.** Without one the broker cannot answer "do you have my order?".
The adapter therefore keeps a write-ahead state file of every send (reference -> parameters -> order number once acknowledged)
and resolves an unacknowledged send by matching the order book on instrument, side, quantity, type, price and time.  Exactly one
match -> found; none inside the settle window or several matches -> ``AmbiguousError`` (the OMS then leaves the order UNKNOWN for
a human); a reference never written to the state file -> ``None``.  Keep ``state_file`` on durable storage.

UNVERIFIED: see docs/brokers/kotakneo.md (row field names beyond the documented ones, the scrip-master columns and file-paths
response shape, session lifetime, the tag field in the SDK).
"""

from __future__ import annotations

import csv
import io
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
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
from bot.brokers.india import jwt_expiry, make_spec, next_daily_expiry, parse_broker_time
from bot.brokers.ratelimit import RateLimiter, RateSpec
from bot.brokers.refstate import RefState, SentOrder
from bot.brokers.restbase import RestBrokerAdapter
from bot.core.clock import Clock
from bot.core.dataio import dump_json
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

__all__ = ["KotakNeoAdapter"]

FINKEY = "neotradeapi"
NSE_EXPIRY_OFFSET = 315511200  # documented: NSE/CDE F&O epochs count from 1980
SETTLE_WINDOW = timedelta(seconds=45)
_TYPE = {
    OrderType.LIMIT: "L",
    OrderType.MARKET: "MKT",
    OrderType.STOP_LIMIT: "SL",
    OrderType.STOP: "SL-M",
}
_TYPE_BACK = {
    "L": OrderType.LIMIT,
    "MKT": OrderType.MARKET,
    "SL": OrderType.STOP_LIMIT,
    "SL-M": OrderType.STOP,
}
_PRODUCT = {ProductType.CNC: "CNC", ProductType.MIS: "MIS", ProductType.NRML: "NRML"}
_PRODUCT_BACK = {v: k for k, v in _PRODUCT.items()}
_SEGMENT = {"NSE": "nse_cm", "BSE": "bse_cm", "NFO": "nse_fo"}
_INTERVALS = {
    Timeframe.M1: "1min",
    Timeframe.M5: "5min",
    Timeframe.M15: "15min",
    Timeframe.M30: "30min",
    Timeframe.H1: "60min",
    Timeframe.D1: "D",
}
_WORKING = {
    "open",
    "trigger pending",
    "after market order req received",
    "modified",
    "modify pending",
    "cancel pending",
}
_INTERIM = {"open pending", "validation pending", "put order req received", "pending"}
_AUTH_WORDS = ("token", "unauthor", "session", "invalid credentials")


def status_for(raw: str, filled: Decimal) -> OrderStatus:
    s = raw.strip().lower()
    if s in ("complete", "traded", "executed"):
        return OrderStatus.FILLED
    if s in ("cancelled", "canceled"):
        return OrderStatus.CANCELLED
    if s == "rejected":
        return OrderStatus.REJECTED
    if s in _INTERIM:
        return OrderStatus.SUBMITTING
    if s in _WORKING:
        return OrderStatus.PARTIALLY_FILLED if filled > 0 else OrderStatus.ACKNOWLEDGED
    return OrderStatus.UNKNOWN


class KotakNeoAdapter(RestBrokerAdapter):
    name = "kotakneo"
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
    max_ref_length = 40  # the reference is local only (never sent to the broker)

    def __init__(
        self,
        consumer_key: Secret,
        trade_token: Secret,
        *,
        sid: str,
        base_url: str,
        ucc: str,
        state_file: Path,
        token_issued_at: datetime,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Clock | None = None,
        limiter: RateLimiter | None = None,
        poll_seconds: float = 2.0,
        guard_duplicates: bool = True,
        segments: Sequence[str] = ("NSE", "NFO"),
    ) -> None:
        super().__init__(clock=clock, poll_seconds=poll_seconds, guard_duplicates=guard_duplicates)
        self._consumer, self._trade, self._sid = consumer_key, trade_token, sid
        self.ucc, self.token_issued_at, self._segments = ucc, token_issued_at, tuple(segments)
        self._state = RefState(state_file)
        self._index: dict[tuple[str, str], InstrumentSpec] = {}  # (segment, trading symbol) -> spec
        self._reported: dict[str, Decimal] = {}
        shared = limiter or RateLimiter(
            {"default": RateSpec(Decimal("5"), 5), "orders": RateSpec(Decimal("8"), 8)}
        )
        self._rest = RestClient(
            base_url.rstrip("/"),
            headers=self._order_headers,
            limiter=shared,
            error_mapper=self._map_error,
            transport=transport,
        )
        self._data = RestClient(
            base_url.rstrip("/"), headers=self._data_headers, limiter=shared, transport=transport
        )
        self._http = httpx.AsyncClient(transport=transport, timeout=120)

    # ------------------------------------------------------------------ plumbing
    def _order_headers(self) -> dict[str, str]:
        return {
            "accept": "application/json",
            "Sid": self._sid,
            "Auth": self._trade.reveal(),
            "neo-fin-key": FINKEY,
        }

    def _data_headers(self) -> dict[str, str]:
        return {"accept": "application/json", "Authorization": self._consumer.reveal()}

    @staticmethod
    def _map_error(status: int, body: Any, text: str) -> AdapterError | None:
        message = text[:200]
        if isinstance(body, dict):
            message = str(body.get("emsg") or body.get("message") or message)
        if status in (401, 403) or any(w in message.lower() for w in _AUTH_WORDS):
            return AuthError(f"Kotak Neo rejected the session: {message}")
        if status in (400, 422):
            return OrderRejectedError(message, str(status))
        return None

    @property
    def session_expires_at(self) -> datetime:
        return jwt_expiry(self._trade.reveal()) or next_daily_expiry(
            self.token_issued_at, time(0, 0)
        )

    async def aclose(self) -> None:
        self._connected = False
        await self._rest.aclose()
        await self._data.aclose()
        await self._http.aclose()

    async def _form(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        endpoint: str = "default",
        mutating: bool = False,
    ) -> Any:
        res = await self._rest.request(
            "POST", path, data={"jData": dump_json(payload)}, endpoint=endpoint, mutating=mutating
        )
        return self._unwrap(res, mutating=mutating)

    async def _get(self, path: str) -> Any:
        return self._unwrap(await self._rest.request("GET", path), mutating=False)

    @staticmethod
    def _unwrap(res: Any, *, mutating: bool) -> Any:
        if not isinstance(res, dict):
            cls = AmbiguousError if mutating else TransientError
            raise cls("Kotak Neo returned a non-JSON answer")
        if res.get("stat") in ("Ok", "ok") or res.get("stCode") == 200:
            return res
        message, code = str(res.get("emsg") or "request failed"), str(res.get("stCode", ""))
        if any(w in message.lower() for w in _AUTH_WORDS):
            raise AuthError(f"Kotak Neo rejected the session: {message}")
        if "rate" in message.lower() and "limit" in message.lower():
            raise RateLimitError(message, timedelta(seconds=1))
        raise OrderRejectedError(
            message, code or "REJECTED"
        )  # a structured Not_Ok is a definite answer

    # ------------------------------------------------------------------ session
    async def _login(self) -> None:
        if self._clock.now() >= self.session_expires_at:
            raise AuthError("the Kotak Neo trade token has expired: log in again (TOTP + MPIN)")
        await self._limits()

    async def _limits(self) -> dict[str, Any]:
        return await self._form("/quick/user/limits", {"seg": "ALL", "exch": "ALL", "prod": "ALL"})

    async def _ping(self) -> HealthStatus:
        await self._limits()
        return HealthStatus(
            ok=True,
            detail="Kotak Neo session valid",
            checked_at=self._clock.now(),
            session_expires_at=self.session_expires_at,
        )

    async def _account(self) -> AccountSummary:
        d = await self._limits()
        net, used = to_decimal(d["Net"]), to_decimal(d.get("MarginUsed") or 0)
        cash = to_decimal(d.get("NotionalCash") or net)
        return AccountSummary(
            account_id=self.ucc,
            broker=self.name,
            equity=Money(amount=net, currency="INR"),
            cash=Money(amount=max(ZERO, cash), currency="INR"),
            margin_used=Money(amount=used, currency="INR"),
            margin_available=Money(amount=max(ZERO, net - used), currency="INR"),
            as_of=self._clock.now(),
        )

    def _spec_for(self, segment: Any, symbol: Any) -> InstrumentSpec | None:
        return self._index.get((str(segment).lower(), str(symbol)))

    async def _positions(self) -> list[Position]:
        out: list[Position] = []
        for r in (await self._get("/quick/user/positions")).get("data") or []:
            bought = to_decimal(r.get("flBuyQty") or 0) + to_decimal(r.get("cfBuyQty") or 0)
            sold = to_decimal(r.get("flSellQty") or 0) + to_decimal(r.get("cfSellQty") or 0)
            net = bought - sold
            if net == 0:
                continue
            spec = self._spec_for(r.get("exSeg"), r.get("trdSym"))
            if spec is None:
                raise AdapterError(
                    f"position in {r.get('trdSym')} is not in the scrip master; refresh it"
                )
            amt = (
                to_decimal(r.get("buyAmt") or 0) + to_decimal(r.get("cfBuyAmt") or 0)
                if net > 0
                else to_decimal(r.get("sellAmt") or 0) + to_decimal(r.get("cfSellAmt") or 0)
            )
            avg = amt / (bought if net > 0 else sold)
            out.append(
                Position(
                    instrument=spec.instrument,
                    quantity=net,
                    avg_price=avg,
                    mark_price=None,
                    product=_PRODUCT_BACK.get(str(r.get("prod")), ProductType.CNC),
                    broker=self.name,
                    account_id=self.ucc,
                    updated_at=self._clock.now(),
                )
            )
        return out

    # ------------------------------------------------------------------ orders
    def _ref_for(self, order_no: str) -> str | None:
        return self._state.ref_for(order_no)

    def _to_order(self, r: dict[str, Any], ref: str | None) -> BrokerOrder:
        qty = to_decimal(r["qty"])
        filled = to_decimal(r.get("fldQty") or r.get("flQty") or 0)
        spec = self._spec_for(r.get("exSeg"), r.get("trdSym"))
        otype = _TYPE_BACK.get(str(r.get("prcTp")), OrderType.LIMIT)
        price = to_decimal(r["prc"]) if r.get("prc") not in (None, "", "0", "0.00", 0) else None
        trig = (
            to_decimal(r["trgPrc"]) if r.get("trgPrc") not in (None, "", "0", "0.00", 0) else None
        )
        raw = str(r.get("ordSt") or "")
        return BrokerOrder(
            client_order_id=ref,
            client_ref=ref,
            broker_order_id=str(r["nOrdNo"]),
            status=status_for(raw, filled),
            instrument_key=spec.key if spec else f"UNKNOWN:{r.get('trdSym')}",
            side=Side.BUY if str(r.get("trnsTp")).upper().startswith("B") else Side.SELL,
            order_type=otype,
            quantity=qty,
            filled_quantity=min(filled, qty),
            avg_fill_price=to_decimal(r["avgPrc"]) if filled > 0 and r.get("avgPrc") else None,
            limit_price=price if otype in (OrderType.LIMIT, OrderType.STOP_LIMIT) else None,
            stop_price=trig,
            time_in_force=TimeInForce.IOC
            if str(r.get("vldt", "")).upper() == "IOC"
            else TimeInForce.DAY,
            reject_reason=str(r["rejRsn"]) if r.get("rejRsn") else None,
            updated_at=parse_broker_time(r["ordDtTm"], self._clock.now())
            if r.get("ordDtTm")
            else self._clock.now(),
            raw_status=raw,
        )

    async def _book(self) -> list[dict[str, Any]]:
        return (await self._get("/quick/user/orders")).get("data") or []

    async def _open_orders(self) -> list[BrokerOrder]:
        live = {OrderStatus.SUBMITTING, OrderStatus.ACKNOWLEDGED, OrderStatus.PARTIALLY_FILLED}
        orders = [self._to_order(r, self._ref_for(str(r["nOrdNo"]))) for r in await self._book()]
        return [o for o in orders if o.status in live]

    async def _order_by_ref(self, ref: str) -> BrokerOrder | None:
        sent = self._state.entries.get(ref)
        if sent is None:
            return None  # this adapter never attempted it
        book = await self._book()
        if sent.order_no is not None:
            row = next((r for r in book if str(r["nOrdNo"]) == sent.order_no), None)
            if row is None:
                raise AmbiguousError(
                    f"order {sent.order_no} is acknowledged but not in the order book yet"
                )
            return self._to_order(row, ref)
        claimed = self._state.claimed()
        since = sent.sent_time - timedelta(seconds=5)
        matches = []
        for r in book:
            if str(r["nOrdNo"]) in claimed:
                continue
            if f"{str(r.get('exSeg')).lower()}|{r.get('trdSym')}" != sent.instrument:
                continue
            if not self._same_order(r, sent):
                continue
            try:
                placed = parse_broker_time(r["ordDtTm"], self._clock.now())
            except (KeyError, ValueError) as exc:
                raise AmbiguousError(
                    "cannot read an order timestamp to match the unacknowledged send"
                ) from exc
            if placed >= since:
                matches.append(r)
        if len(matches) == 1:
            self._state.bind(ref, str(matches[0]["nOrdNo"]))
            return self._to_order(matches[0], ref)
        if len(matches) > 1:
            raise AmbiguousError(
                f"{len(matches)} identical orders could be the unacknowledged send {ref}"
            )
        if self._clock.now() - sent.sent_time < SETTLE_WINDOW:
            raise AmbiguousError(
                f"send {ref} is not in the order book yet; waiting for it to settle"
            )
        return None

    @staticmethod
    def _same_order(r: dict[str, Any], sent: SentOrder) -> bool:
        side_ok = str(r.get("trnsTp")).upper()[:1] == sent.side
        qty_ok = to_decimal(r["qty"]) == to_decimal(sent.quantity)
        type_ok = (
            _TYPE_BACK.get(str(r.get("prcTp")), OrderType.LIMIT) is _TYPE_BACK[sent.order_type]
        )
        price_ok = sent.order_type == "MKT" or to_decimal(r.get("prc") or 0) == to_decimal(
            sent.price
        )
        return side_ok and qty_ok and type_ok and price_ok

    def _validate(self, req: OrderRequest) -> None:
        if (
            req.order_type not in _TYPE
            or req.time_in_force not in (TimeInForce.DAY, TimeInForce.IOC)
            or req.product not in _PRODUCT
        ):
            raise OrderRejectedError("order shape not mapped for Kotak Neo", "UNSUPPORTED")
        if req.instrument.key not in self._specs:
            raise OrderRejectedError(f"{req.instrument.key} is not in the scrip master", "UNKNOWN")

    @staticmethod
    def _venue(spec: InstrumentSpec) -> tuple[str, str, str]:
        segment, token, symbol = spec.tokens["kotakneo"].split("|", 2)
        return segment, token, symbol

    async def _place(self, req: OrderRequest, ref: str) -> OrderAck:
        spec = self._specs[req.instrument.key]
        segment, _token, symbol = self._venue(spec)
        price = format(req.limit_price, "f") if req.limit_price is not None else "0"
        body = {
            "am": "NO",
            "dq": "0",
            "es": segment,
            "mp": "0",
            "pc": _PRODUCT[req.product],
            "pf": "N",
            "pr": price,
            "pt": _TYPE[req.order_type],
            "qt": str(int(req.quantity)),
            "rt": "IOC" if req.time_in_force is TimeInForce.IOC else "DAY",
            "tp": format(req.stop_price, "f") if req.stop_price is not None else "0",
            "ts": symbol,
            "tt": "B" if req.side is Side.BUY else "S",
        }
        self._state.prune(self._clock.now())
        self._state.record(  # write-ahead: persisted before the request leaves
            ref,
            SentOrder(
                f"{segment}|{symbol}",
                body["tt"],
                body["qt"],
                body["pt"],
                price,
                self._clock.now().isoformat(),
            ),
        )
        try:
            res = await self._form(
                "/quick/order/rule/ms/place", body, endpoint="orders", mutating=True
            )
        except (OrderRejectedError, AuthError, RateLimitError, TransientError):
            self._state.forget(ref)  # a definite "not placed": nothing to resolve later
            raise
        if not res.get("nOrdNo"):
            raise AmbiguousError(
                "Kotak Neo answered Ok without an order number: the order may exist"
            )
        self._state.bind(ref, str(res["nOrdNo"]))
        return OrderAck(
            client_order_id=req.client_order_id,
            broker_order_id=str(res["nOrdNo"]),
            status=OrderStatus.ACKNOWLEDGED,
            received_at=self._clock.now(),
        )

    async def _modify(self, broker_order_id: str, changes: OrderChanges) -> OrderAck:
        row = next((r for r in await self._book() if str(r["nOrdNo"]) == broker_order_id), None)
        if row is None:
            raise OrderRejectedError("order not found", "404")
        spec = self._spec_for(row.get("exSeg"), row.get("trdSym"))
        if spec is None:
            raise OrderRejectedError("order's instrument is not in the scrip master", "UNKNOWN")
        _segment, token, symbol = self._venue(spec)
        body = {
            "no": broker_order_id,
            "tk": token,
            "ts": symbol,
            "tt": str(row["trnsTp"])[:1].upper(),
            "qt": str(int(changes.quantity))
            if changes.quantity is not None
            else str(int(to_decimal(row["qty"]))),
            "pr": format(changes.limit_price, "f")
            if changes.limit_price is not None
            else str(row.get("prc") or "0"),
            "pt": str(row["prcTp"]),
            "tp": format(changes.stop_price, "f")
            if changes.stop_price is not None
            else str(row.get("trgPrc") or "0"),
            "pc": str(row["prod"]),
            "es": str(row["exSeg"]).lower(),
            "vd": str(row.get("vldt") or "DAY"),
            "dq": "0",
            "mp": "0",
            "dd": "NA",
            "fq": str(row.get("fldQty") or "0"),
        }
        res = await self._form("/quick/order/vr/modify", body, endpoint="orders", mutating=True)
        return OrderAck(
            client_order_id="",
            broker_order_id=str(res.get("nOrdNo", broker_order_id)),
            status=OrderStatus.ACKNOWLEDGED,
            received_at=self._clock.now(),
        )

    async def _cancel(self, broker_order_id: str) -> None:
        await self._form(
            "/quick/order/cancel",
            {"on": broker_order_id, "am": "NO"},
            endpoint="orders",
            mutating=True,
        )

    async def _fills(self, since: datetime) -> list[Fill]:
        out: list[Fill] = []
        seen: dict[str, int] = {}
        for t in (await self._get("/quick/user/trades")).get("data") or []:
            spec = self._spec_for(t.get("exSeg"), t.get("trdSym"))
            when = (
                parse_broker_time(t["exTm"], self._clock.now())
                if t.get("exTm")
                else self._clock.now()
            )
            if spec is None or when < since:
                continue
            order_no = str(t["nOrdNo"])
            base = f"{order_no}-{t.get('exTm')}-{t['qty']}-{t['avgPrc']}"
            seen[base] = seen.get(base, 0) + 1  # identical consecutive fills stay distinct
            out.append(
                Fill(
                    fill_id=f"{base}-{seen[base]}",
                    broker=self.name,
                    client_order_id=self._ref_for(order_no),
                    broker_order_id=order_no,
                    instrument_key=spec.key,
                    side=Side.BUY if str(t.get("trnsTp")).upper().startswith("B") else Side.SELL,
                    quantity=to_decimal(t["qty"]),
                    price=to_decimal(t["avgPrc"]),
                    exchange_ts=when,
                    receive_ts=self._clock.now(),
                )
            )
        return out

    # ------------------------------------------------------------------ data
    async def _quotes(self, instruments: Sequence[Instrument]) -> list[Quote]:
        wanted = []
        for i in instruments:
            spec = self._specs.get(i.key)
            if spec is not None:
                segment, token, _ = self._venue(spec)
                wanted.append(f"{segment}|{token}")
        if not wanted:
            return []
        rows = await self._data.request(
            "GET", f"/script-details/1.0/quotes/neosymbol/{','.join(wanted)}/all"
        )
        now, out = self._clock.now(), []
        for row in rows if isinstance(rows, list) else (rows or {}).get("data", []):
            spec = self._token_spec(str(row.get("exchange")), str(row.get("exchange_token")))
            if spec is None:
                continue
            depth = row.get("depth") or {}
            bid, ask = (depth.get("buy") or [{}])[0], (depth.get("sell") or [{}])[0]
            out.append(
                Quote(
                    instrument_key=spec.key,
                    bid=to_decimal(bid["price"]) if bid.get("price") else None,
                    ask=to_decimal(ask["price"]) if ask.get("price") else None,
                    last=to_decimal(row["ltp"]) if row.get("ltp") not in (None, "") else None,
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

    def _token_spec(self, segment: str, token: str) -> InstrumentSpec | None:
        return next(
            (
                s
                for s in self._specs.values()
                if s.tokens["kotakneo"].startswith(f"{segment.lower()}|{token}|")
            ),
            None,
        )

    async def _bars(
        self, inst: Instrument, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        interval = _INTERVALS.get(tf)
        if interval is None:
            raise AdapterError(
                f"Kotak Neo history offers 1/5/15/30/60-minute and daily bars, not {tf.value}"
            )
        segment, token, _ = self._venue(self._specs[inst.key])
        res = await self._data.request(
            "GET",
            "/market-data/1.0/historical/details",
            params={
                "neosymbol": f"{segment}|{token}",
                "fromdate": start.date().isoformat(),
                "todate": end.date().isoformat(),
                "interval": interval,
            },
        )
        if not isinstance(res, dict) or str(res.get("status")).lower() != "success":
            raise TransientError(
                f"Kotak Neo history failed: {(res or {}).get('fault') if isinstance(res, dict) else res}"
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
                exchange_ts=parse_broker_time(str(c[0]), now),
                receive_ts=now,
            )
            for c in (res.get("data") or {}).get("candles", [])
        ]

    async def _master(self) -> list[InstrumentSpec]:
        paths = await self._data.request("GET", "/script-details/1.0/masterscrip/file-paths")
        urls = _collect_urls(paths)
        wanted = {"nse_cm": "NSE", "nse_fo": "NFO", "bse_cm": "BSE"}
        today, specs = self._clock.now().date(), []
        for url in urls:
            name = url.rsplit("/", 1)[-1].lower()
            seg = next((s for s in wanted if name.startswith(s)), None)
            if seg is None or wanted[seg] not in self._segments:
                continue
            try:
                response = await self._http.get(url)
            except httpx.TransportError as exc:
                raise TransientError(f"scrip master: {type(exc).__name__}") from exc
            if response.status_code != 200:
                raise TransientError(f"scrip master {name}: HTTP {response.status_code}")
            for row in _read_table(response.text):
                spec = self._spec_from_row(row, seg, today)
                if spec is not None:
                    specs.append(spec)
        self._index = {
            (s.tokens["kotakneo"].split("|", 2)[0], s.tokens["kotakneo"].split("|", 2)[2]): s
            for s in specs
        }
        return specs

    def _spec_from_row(self, r: dict[str, str], seg: str, today: date) -> InstrumentSpec | None:
        """Documented columns: pSymbol, pExchSeg, pTrdSymbol, lLotSize, lExpiryDate. The rest are from memory (UNVERIFIED):
        pInstType, pOptionType, dStrikePrice (x100), dTickSize (paise), pGroup."""
        symbol, token = r.get("ptrdsymbol", "").strip(), r.get("psymbol", "").strip()
        if not symbol or not token:
            return None
        itype_raw, opt = (
            r.get("pinsttype", "").strip().upper(),
            r.get("poptiontype", "").strip().upper(),
        )
        expiry = None
        if seg == "nse_fo":
            try:
                expiry = datetime.fromtimestamp(
                    int(r["lexpirydate"]) + NSE_EXPIRY_OFFSET, UTC
                ).date()
            except (KeyError, ValueError):
                return None
            if itype_raw.startswith("FUT"):
                itype = "FUT"
            elif opt in ("CE", "PE"):
                itype = opt
            else:
                return None
        else:
            if r.get("pgroup", "EQ").strip().upper() not in ("EQ", ""):
                return None
            itype = "EQ"
        strike = None
        if itype in ("CE", "PE"):
            raw = r.get("dstrikeprice", "").strip()
            strike = str(Decimal(raw) / 100) if raw else None
        tick = r.get("dticksize", "").strip()
        return make_spec(
            broker=self.name,
            exchange={"nse_cm": "NSE", "bse_cm": "BSE", "nse_fo": "NFO"}[seg],
            itype=itype,
            symbol=symbol.removesuffix("-EQ") if itype == "EQ" else symbol,
            as_of=today,
            native_key="kotakneo",
            native_id=f"{seg}|{token}|{symbol}",
            name=r.get("psymbolname") or None,
            underlying=r.get("psymbolname") or None,
            lot=r.get("llotsize", "").strip() or 1,
            tick=str(Decimal(tick) / 100) if tick else None,
            expiry=expiry,
            strike=strike,
        )


def _collect_urls(payload: Any) -> list[str]:
    """The file-paths response shape is not documented: take every string that looks like a CSV URL."""
    found: list[str] = []
    if isinstance(payload, str):
        if payload.lower().split("?")[0].endswith(".csv"):
            found.append(payload)
    elif isinstance(payload, dict):
        for v in payload.values():
            found.extend(_collect_urls(v))
    elif isinstance(payload, list):
        for v in payload:
            found.extend(_collect_urls(v))
    return found


def _read_table(text: str) -> list[dict[str, str]]:
    reader = csv.reader(io.StringIO(text))
    try:
        header = [h.strip().replace(" ", "").replace(";", "").lower() for h in next(reader)]
    except StopIteration:
        return []
    return [dict(zip(header, (c.strip() for c in row), strict=False)) for row in reader if row]
