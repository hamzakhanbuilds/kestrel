"""cTrader Open API adapter (FX spot through cTrader brokers; demo and live).

Docs read 2026-10-02 (help.ctrader.com/open-api: overview, messages, model messages).  Confirmed there: Protocol Buffers over
TCP/WebSocket **and JSON**; live/demo hosts ``live|demo.ctraderapi.com:5035``; application auth (``clientId``/``clientSecret``)
then account auth (``ctidTraderAccountId`` + ``accessToken``); ``ProtoOANewOrderReq`` (``symbolId``, ``orderType`` MARKET/LIMIT/
STOP/MARKET_RANGE/STOP_LIMIT, ``tradeSide`` BUY/SELL, ``volume`` **in 1/100 of a unit**, ``limitPrice``/``stopPrice``,
``timeInForce`` GTD/GTC/IOC/FOK/MOO, ``clientOrderId`` <= 50 characters, ``label``, ``comment``); cancel/amend by ``orderId``;
``ProtoOAExecutionEvent`` / ``ProtoOAOrderErrorEvent`` / ``ProtoOAErrorRes`` (``errorCode``, ``retryAfter``); reconcile (open
positions + pending orders); deal list; symbol list/by id (``digits``, ``pipPosition``, ``lotSize``, ``minVolume``,
``stepVolume``, ``maxVolume``); spot events with prices in **1/100000** units; trendbars as low + deltas; trader
(``balance``, ``moneyDigits``); limits **50 requests/second, 5/second for historical data per connection**.

Numeric enum values and the payload numbers outside the ones the docs list (2100-2103, 2106, 2108, 2109, 2114/2115, 2121/2122,
2126, 2132, 2137/2138) are from the author's memory of the protocol files and UNVERIFIED (docs/brokers/ctrader.md).  The JSON
framing in :mod:`bot.brokers.ctrader.connection` is unverified too.

Hedging accounts open a *new opposite position* instead of closing one, which would silently double exposure.  The adapter
therefore refuses to connect unless the account is known to be **netted** (the trader record's ``accountType`` says so, or the
caller passes ``netting_confirmed=True``).
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from bot.brokers.base import (
    AdapterError,
    AmbiguousError,
    AuthError,
    BrokerOrder,
    HealthStatus,
    OrderChanges,
    OrderRejectedError,
    RateLimitError,
)
from bot.brokers.ctrader.connection import CtraderConnection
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
from bot.core.ticks import TickTable

__all__ = ["CtraderAdapter"]

# payload types (documented ones marked D)
APP_AUTH, ACCOUNT_AUTH = 2100, 2102  # D
NEW_ORDER, CANCEL_ORDER, AMEND_ORDER = 2106, 2108, 2109  # D
SYMBOLS_LIST, SYMBOL_BY_ID = 2114, 2116  # D (2114/2115), 2116 memory
TRADER = 2121  # D
RECONCILE, SUBSCRIBE_SPOTS = 2124, 2127
EXECUTION_EVENT, SPOT_EVENT, ORDER_ERROR_EVENT = 2126, 2131, 2132  # D (2126, 2132)
DEAL_LIST, TRENDBARS = 2133, 2137  # D (2137)
ERROR_RES, ORDER_LIST = 2142, 2175
_RESPONSE = {
    APP_AUTH: 2101,
    ACCOUNT_AUTH: 2103,
    TRADER: 2122,
    RECONCILE: 2125,
    SYMBOLS_LIST: 2115,
    SYMBOL_BY_ID: 2117,
    DEAL_LIST: 2134,
    TRENDBARS: 2138,
    ORDER_LIST: 2176,
    SUBSCRIBE_SPOTS: 2128,
}

# enums (memory, UNVERIFIED): ProtoOAOrderType, TradeSide, TimeInForce, OrderStatus, ExecutionType
_TYPE = {OrderType.MARKET: 1, OrderType.LIMIT: 2, OrderType.STOP: 3, OrderType.STOP_LIMIT: 6}
_TYPE_BACK = {v: k for k, v in _TYPE.items()}
_TIF = {TimeInForce.GTC: 2, TimeInForce.IOC: 3, TimeInForce.FOK: 4}
_TIF_BACK = {v: k for k, v in _TIF.items()}
BUY, SELL = 1, 2
ST_ACCEPTED, ST_FILLED, ST_REJECTED, ST_EXPIRED, ST_CANCELLED = 1, 2, 3, 4, 5
EX_REJECTED = 7
NETTED = 1  # ProtoOAAccountType: HEDGED=0, NETTED=1, SPREAD_BETTING=2
_PERIOD = {
    Timeframe.M1: 1,
    Timeframe.M5: 5,
    Timeframe.M15: 7,
    Timeframe.M30: 8,
    Timeframe.H1: 9,
    Timeframe.H4: 10,
    Timeframe.D1: 12,
    Timeframe.W1: 13,
}
_PERIOD_MINUTES = {1: 1, 5: 5, 7: 15, 8: 30, 9: 60, 10: 240, 12: 1440, 13: 10080}
_FX = re.compile(r"^[A-Z]{6}$")
PRICE_SCALE = Decimal(100_000)
VOLUME_SCALE = Decimal(100)


def status_for(code: int | None, filled: Decimal) -> OrderStatus:
    if code == ST_FILLED:
        return OrderStatus.FILLED
    if code in (ST_CANCELLED, ST_EXPIRED):
        return OrderStatus.CANCELLED
    if code == ST_REJECTED:
        return OrderStatus.REJECTED
    if code == ST_ACCEPTED:
        return OrderStatus.PARTIALLY_FILLED if filled > 0 else OrderStatus.ACKNOWLEDGED
    return OrderStatus.UNKNOWN


def map_error(code: str, description: str, retry_after: float | None = None) -> AdapterError:
    up = code.upper()
    if "AUTH" in up or "TOKEN" in up or "UNAUTHORI" in up or up == "ACCESS_DENIED":
        return AuthError(f"cTrader rejected the credentials: {code} {description}")
    if "FREQUENCY" in up or "RATE" in up or "TOO_MANY" in up:
        return RateLimitError(f"cTrader throttled: {code}", timedelta(seconds=retry_after or 1))
    return OrderRejectedError(f"{code}: {description}".strip(": "), code)


class CtraderAdapter(RestBrokerAdapter):
    name = "ctrader"
    capabilities = frozenset({Capability.FX, Capability.SHORTING})
    max_ref_length = 50  # documented clientOrderId limit

    def __init__(
        self,
        connection: CtraderConnection,
        *,
        client_id: str,
        client_secret: Secret,
        access_token: Secret,
        ctid_account_id: int,
        token_expires_at: datetime | None = None,
        account_currency: str = "USD",
        netting_confirmed: bool = False,
        symbols: Sequence[str] | None = None,
        paper: bool = True,
        clock: Clock | None = None,
        limiter: RateLimiter | None = None,
        poll_seconds: float = 1.0,
        guard_duplicates: bool = True,
    ) -> None:
        super().__init__(clock=clock, poll_seconds=poll_seconds, guard_duplicates=guard_duplicates)
        self.paper = paper
        self._conn = connection
        self._client_id, self._secret, self._token = client_id, client_secret, access_token
        self._ctid, self._expires, self._ccy = ctid_account_id, token_expires_at, account_currency
        self._netting_confirmed = netting_confirmed
        self._wanted = frozenset(symbols) if symbols is not None else None
        self._by_id: dict[int, InstrumentSpec] = {}
        self._money_digits = 2
        self._limiter = limiter or RateLimiter(
            {"default": RateSpec(Decimal("30"), 30), "history": RateSpec(Decimal("4"), 4)}
        )

    # ------------------------------------------------------------------ plumbing
    @property
    def session_expires_at(self) -> datetime | None:
        return self._expires

    async def disconnect(self) -> None:
        await self._conn.close()
        await super().disconnect()

    async def aclose(self) -> None:
        await self.disconnect()

    async def _call(
        self,
        ptype: int,
        payload: dict[str, Any],
        *,
        mutating: bool = False,
        endpoint: str = "default",
    ) -> dict[str, Any]:
        await self._limiter.acquire(endpoint)
        reply_type, body = await self._conn.request(
            ptype, {"ctidTraderAccountId": self._ctid, **payload}, mutating=mutating
        )
        if reply_type in (ERROR_RES, ORDER_ERROR_EVENT):
            raise map_error(
                str(body.get("errorCode", "")),
                str(body.get("description", "")),
                body.get("retryAfter"),
            )
        if reply_type == EXECUTION_EVENT and body.get("executionType") == EX_REJECTED:
            raise map_error(str(body.get("errorCode", "REJECTED")), "order rejected")
        expected = _RESPONSE.get(ptype)
        if expected is not None and reply_type != expected:
            raise AdapterError(f"unexpected cTrader reply {reply_type} to request {ptype}")
        return body

    # ------------------------------------------------------------------ session
    async def _login(self) -> None:
        if self._expires is not None and self._clock.now() >= self._expires:
            raise AuthError("the cTrader access token has expired: re-authorise the application")
        if not self._conn.connected:
            await self._conn.connect()
        await self._limiter.acquire("default")
        reply, body = await self._conn.request(
            APP_AUTH, {"clientId": self._client_id, "clientSecret": self._secret.reveal()}
        )
        if reply == ERROR_RES:
            raise map_error(str(body.get("errorCode", "AUTH")), str(body.get("description", "")))
        await self._call(ACCOUNT_AUTH, {"accessToken": self._token.reveal()})
        trader = (await self._call(TRADER, {})).get("trader") or {}
        acct_type = trader.get("accountType")
        if acct_type is not None and int(acct_type) != NETTED:
            raise AuthError(
                "this cTrader account is not NETTED: a hedging account would open opposite positions instead of closing"
            )
        if acct_type is None and not self._netting_confirmed:
            raise AuthError(
                "cannot tell whether the cTrader account is NETTED: pass netting_confirmed=True once you have checked"
            )
        self._money_digits = int(trader.get("moneyDigits", 2))

    async def _ping(self) -> HealthStatus:
        await self._call(TRADER, {})
        return HealthStatus(
            ok=self._conn.connected,
            detail=f"cTrader {'demo' if self.paper else 'LIVE'} session",
            checked_at=self._clock.now(),
            session_expires_at=self._expires,
        )

    async def _account(self) -> AccountSummary:
        trader = (await self._call(TRADER, {})).get("trader") or {}
        balance = to_decimal(trader["balance"]) / (
            Decimal(10) ** int(trader.get("moneyDigits", self._money_digits))
        )
        return AccountSummary(
            account_id=str(self._ctid),
            broker=self.name,
            equity=Money(amount=balance, currency=self._ccy),
            cash=Money(amount=balance, currency=self._ccy),
            margin_used=Money(
                amount=ZERO, currency=self._ccy
            ),  # not in the trader record: UNVERIFIED how to obtain it
            margin_available=Money(amount=balance, currency=self._ccy),
            as_of=self._clock.now(),
        )

    # ------------------------------------------------------------------ instruments
    async def _master(self) -> list[InstrumentSpec]:
        listing = (await self._call(SYMBOLS_LIST, {})).get("symbol") or []
        names = {
            int(s["symbolId"]): str(s["symbolName"])
            for s in listing
            if _FX.match(str(s.get("symbolName", "")))
            and s.get("enabled", True)
            and (self._wanted is None or s["symbolName"] in self._wanted)
        }
        today, out = self._clock.now().date(), []
        ids = sorted(names)
        for i in range(0, len(ids), 50):
            details = (await self._call(SYMBOL_BY_ID, {"symbolId": ids[i : i + 50]})).get(
                "symbol"
            ) or []
            for d in details:
                name = names[int(d["symbolId"])]
                step = to_decimal(d["stepVolume"]) / VOLUME_SCALE
                if step <= 0:
                    continue
                digits = int(d["digits"])
                out.append(
                    InstrumentSpec(
                        instrument=Instrument(
                            symbol=name,
                            exchange="FOREX",
                            asset_class=AssetClass.FX,
                            currency=name[3:],
                        ),
                        name=f"{name[:3]}/{name[3:]}",
                        tokens={"ctrader": str(d["symbolId"])},
                        lot_size=step,
                        qty_step=step,
                        min_quantity=max(to_decimal(d["minVolume"]) / VOLUME_SCALE, step),
                        freeze_quantity=to_decimal(d["maxVolume"]) / VOLUME_SCALE
                        if d.get("maxVolume")
                        else None,
                        tick_table=TickTable.flat(format(Decimal(1).scaleb(-digits), "f")),
                        allows_short=True,
                        allows_fractional=step < 1,
                        as_of=today,
                        source=self.name,
                    )
                )
        self._by_id = {int(s.tokens["ctrader"]): s for s in out}
        return out

    # ------------------------------------------------------------------ positions / orders
    async def _positions(self) -> list[Position]:
        res = await self._call(RECONCILE, {})
        net: dict[
            int, tuple[Decimal, Decimal, Decimal]
        ] = {}  # symbol -> (signed qty, cost of long, cost of short)
        for p in res.get("position") or []:
            td = p["tradeData"]
            qty = to_decimal(td["volume"]) / VOLUME_SCALE
            long_ = int(td["tradeSide"]) == BUY
            q, lc, sc = net.get(int(td["symbolId"]), (ZERO, ZERO, ZERO))
            price = to_decimal(p["price"])
            net[int(td["symbolId"])] = (
                q + (qty if long_ else -qty),
                lc + (qty * price if long_ else ZERO),
                sc + (ZERO if long_ else qty * price),
            )
        out: list[Position] = []
        for sid, (qty, lcost, scost) in net.items():
            if qty == 0:
                continue
            spec = self._by_id.get(sid)
            if spec is None:
                raise AdapterError(
                    f"position in symbol {sid} is not in the instrument master; refresh it"
                )
            out.append(
                Position(
                    instrument=spec.instrument,
                    quantity=qty,
                    avg_price=(lcost if qty > 0 else scost) / abs(qty),
                    mark_price=None,
                    product=ProductType.MARGIN,
                    broker=self.name,
                    account_id=str(self._ctid),
                    updated_at=self._clock.now(),
                )
            )
        return out

    def _to_order(self, o: dict[str, Any]) -> BrokerOrder:
        td = o["tradeData"]
        qty = to_decimal(td["volume"]) / VOLUME_SCALE
        filled = to_decimal(o.get("executedVolume") or 0) / VOLUME_SCALE
        spec = self._by_id.get(int(td["symbolId"]))
        ref = str(o["clientOrderId"]) if o.get("clientOrderId") else None
        otype = _TYPE_BACK.get(int(o.get("orderType", 2)), OrderType.LIMIT)
        return BrokerOrder(
            client_order_id=ref,
            client_ref=ref,
            broker_order_id=str(o["orderId"]),
            status=status_for(
                int(o["orderStatus"]) if o.get("orderStatus") is not None else None, filled
            ),
            instrument_key=spec.key if spec else f"UNKNOWN:{td['symbolId']}",
            side=Side.BUY if int(td["tradeSide"]) == BUY else Side.SELL,
            order_type=otype,
            quantity=qty,
            filled_quantity=min(filled, qty),
            avg_fill_price=to_decimal(o["executionPrice"])
            if filled > 0 and o.get("executionPrice")
            else None,
            limit_price=to_decimal(o["limitPrice"]) if o.get("limitPrice") is not None else None,
            stop_price=to_decimal(o["stopPrice"]) if o.get("stopPrice") is not None else None,
            time_in_force=_TIF_BACK.get(int(o.get("timeInForce", 2)), TimeInForce.GTC),
            reject_reason=None,
            updated_at=datetime.fromtimestamp(
                int(o.get("utcLastUpdateTimestamp") or td.get("openTimestamp") or 0) / 1000, UTC
            )
            if (o.get("utcLastUpdateTimestamp") or td.get("openTimestamp"))
            else self._clock.now(),
            raw_status=str(o.get("orderStatus")),
        )

    async def _open_orders(self) -> list[BrokerOrder]:
        res = await self._call(RECONCILE, {})
        return [self._to_order(o) for o in res.get("order") or []]

    async def _order_by_ref(self, ref: str) -> BrokerOrder | None:
        for o in (await self._call(RECONCILE, {})).get("order") or []:
            if o.get("clientOrderId") == ref:
                return self._to_order(o)
        start = self._clock.now() - timedelta(days=1)
        res = await self._call(
            ORDER_LIST,
            {
                "fromTimestamp": int(start.timestamp() * 1000),
                "toTimestamp": int(self._clock.now().timestamp() * 1000),
            },
        )
        for o in res.get("order") or []:
            if o.get("clientOrderId") == ref:
                return self._to_order(o)
        return None

    def _validate(self, req: OrderRequest) -> None:
        if req.order_type not in _TYPE:
            raise OrderRejectedError(
                f"order type {req.order_type.value} is not mapped for cTrader", "UNSUPPORTED"
            )
        if req.order_type is OrderType.MARKET and req.time_in_force not in (
            TimeInForce.GTC,
            TimeInForce.IOC,
            TimeInForce.FOK,
            TimeInForce.DAY,
        ):
            raise OrderRejectedError("time in force not mapped", "UNSUPPORTED")
        if req.time_in_force not in _TIF and req.time_in_force is not TimeInForce.DAY:
            raise OrderRejectedError(
                f"time in force {req.time_in_force.value} is not mapped for cTrader", "UNSUPPORTED"
            )
        spec = self._specs.get(req.instrument.key)
        if spec is None:
            raise OrderRejectedError(
                f"{req.instrument.key} is not in the instrument master", "UNKNOWN"
            )
        if req.quantity % spec.quantity_step != 0:
            raise OrderRejectedError(
                f"quantity must be a multiple of {spec.quantity_step}", "BAD_VOLUME"
            )

    async def _place(self, req: OrderRequest, ref: str) -> OrderAck:
        spec = self._specs[req.instrument.key]
        payload: dict[str, Any] = {
            "symbolId": int(spec.tokens["ctrader"]),
            "orderType": _TYPE[req.order_type],
            "tradeSide": BUY if req.side is Side.BUY else SELL,
            "volume": int(req.quantity * VOLUME_SCALE),
            "clientOrderId": ref,
            "label": "bot",
        }
        if req.time_in_force in _TIF and req.order_type is not OrderType.MARKET:
            payload["timeInForce"] = _TIF[req.time_in_force]
        if req.limit_price is not None:
            payload["limitPrice"] = wire_number(req.limit_price)
        if req.stop_price is not None:
            payload["stopPrice"] = wire_number(req.stop_price)
        body = await self._call(NEW_ORDER, payload, mutating=True)
        order = body.get("order") or {}
        if not order.get("orderId"):
            raise AmbiguousError(
                "cTrader answered the new order without an orderId: the order may exist"
            )
        return OrderAck(
            client_order_id=req.client_order_id,
            broker_order_id=str(order["orderId"]),
            status=OrderStatus.FILLED
            if int(order.get("orderStatus", 0)) == ST_FILLED
            else OrderStatus.ACKNOWLEDGED,
            received_at=self._clock.now(),
        )

    async def _modify(self, broker_order_id: str, changes: OrderChanges) -> OrderAck:
        payload: dict[str, Any] = {"orderId": int(broker_order_id)}
        if changes.limit_price is not None:
            payload["limitPrice"] = wire_number(changes.limit_price)
        if changes.stop_price is not None:
            payload["stopPrice"] = wire_number(changes.stop_price)
        if changes.quantity is not None:
            payload["volume"] = int(changes.quantity * VOLUME_SCALE)
        await self._call(AMEND_ORDER, payload, mutating=True)
        return OrderAck(
            client_order_id="",
            broker_order_id=broker_order_id,
            status=OrderStatus.ACKNOWLEDGED,
            received_at=self._clock.now(),
        )

    async def _cancel(self, broker_order_id: str) -> None:
        await self._call(CANCEL_ORDER, {"orderId": int(broker_order_id)}, mutating=True)

    async def _fills(self, since: datetime) -> list[Fill]:
        res = await self._call(
            DEAL_LIST,
            {
                "fromTimestamp": int(since.timestamp() * 1000),
                "toTimestamp": int(self._clock.now().timestamp() * 1000),
                "maxRows": 1000,
            },
        )
        refs: dict[int, str | None] = {}
        out: list[Fill] = []
        for d in res.get("deal") or []:
            if int(d.get("dealStatus", 2)) not in (2, 3) or not d.get(
                "filledVolume"
            ):  # FILLED / PARTIALLY_FILLED
                continue
            spec = self._by_id.get(int(d["symbolId"]))
            if spec is None:
                continue
            oid = int(d["orderId"])
            if oid not in refs:
                refs[oid] = await self._ref_of_order(oid)
            out.append(
                Fill(
                    fill_id=str(d["dealId"]),
                    broker=self.name,
                    client_order_id=refs[oid],
                    broker_order_id=str(oid),
                    instrument_key=spec.key,
                    side=Side.BUY if int(d["tradeSide"]) == BUY else Side.SELL,
                    quantity=to_decimal(d["filledVolume"]) / VOLUME_SCALE,
                    price=to_decimal(d["executionPrice"]),
                    exchange_ts=datetime.fromtimestamp(int(d["executionTimestamp"]) / 1000, UTC),
                    receive_ts=self._clock.now(),
                )
            )
        return out

    async def _ref_of_order(self, order_id: int) -> str | None:
        res = await self._call(
            ORDER_LIST,
            {"fromTimestamp": 0, "toTimestamp": int(self._clock.now().timestamp() * 1000)},
        )
        row = next((o for o in res.get("order") or [] if int(o["orderId"]) == order_id), None)
        return str(row["clientOrderId"]) if row and row.get("clientOrderId") else None

    # ------------------------------------------------------------------ data
    async def stream_quotes(self, instruments: list[Instrument]) -> AsyncIterator[Quote]:
        self._require()
        wanted = {
            int(self._specs[i.key].tokens["ctrader"]): self._specs[i.key]
            for i in instruments
            if i.key in self._specs
        }
        if not wanted:
            return
        await self._call(SUBSCRIBE_SPOTS, {"symbolId": list(wanted)})
        last: dict[int, dict[str, Decimal]] = {}
        async for ptype, body in self._conn.events():
            if ptype != SPOT_EVENT or int(body.get("symbolId", 0)) not in wanted:
                continue
            sid = int(body["symbolId"])
            side = last.setdefault(sid, {})
            for field in ("bid", "ask"):
                if body.get(field) is not None:
                    side[field] = to_decimal(body[field]) / PRICE_SCALE
            if "bid" in side and "ask" in side:
                now = self._clock.now()
                ts = (
                    datetime.fromtimestamp(int(body["timestamp"]) / 1000, UTC)
                    if body.get("timestamp")
                    else now
                )
                yield Quote(
                    instrument_key=wanted[sid].key,
                    bid=side["bid"],
                    ask=side["ask"],
                    last=None,
                    bid_size=None,
                    ask_size=None,
                    exchange_ts=ts,
                    receive_ts=now,
                )

    async def _bars(
        self, inst: Instrument, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        period = _PERIOD.get(tf)
        if period is None:
            raise AdapterError(f"cTrader trendbars do not offer {tf.value} here")
        body = await self._call(
            TRENDBARS,
            {
                "period": period,
                "symbolId": int(self._specs[inst.key].tokens["ctrader"]),
                "fromTimestamp": int(start.timestamp() * 1000),
                "toTimestamp": int(end.timestamp() * 1000),
            },
            endpoint="history",
        )
        now = self._clock.now()
        bars = []
        for t in body.get("trendbar") or []:
            low = to_decimal(t["low"])
            bars.append(
                Bar(
                    instrument_key=inst.key,
                    timeframe=tf,
                    open=(low + to_decimal(t.get("deltaOpen") or 0)) / PRICE_SCALE,
                    high=(low + to_decimal(t.get("deltaHigh") or 0)) / PRICE_SCALE,
                    low=low / PRICE_SCALE,
                    close=(low + to_decimal(t.get("deltaClose") or 0)) / PRICE_SCALE,
                    volume=to_decimal(t.get("volume") or 0),
                    exchange_ts=datetime.fromtimestamp(int(t["utcTimestampInMinutes"]) * 60, UTC),
                    receive_ts=now,
                )
            )
        return bars
