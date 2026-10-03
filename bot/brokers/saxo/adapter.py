"""Saxo Bank OpenAPI adapter (stocks/ETFs, FX spot, futures; sim and live gateways).

Docs read 2026-10-02 (developer.saxobank.com: order-placement, algo-orders, rate-limiting, the placeorder reference and the
ExternalReference help article).  Several reference pages returned only endpoint lists, **not field schemas**, so this adapter is
the least verified of the set (docs/brokers/saxo.md).  Confirmed: ``POST /trade/v2/orders`` (``AccountKey``, ``Uic``, ``AssetType``,
``BuySell``, ``Amount``, ``OrderType`` Market/Limit/Stop/StopLimit, ``OrderPrice``, ``StopLimitPrice`` for stop-limits,
``OrderDuration.DurationType``, ``ManualOrder``, ``ExternalReference`` <= 50 characters, **not checked for uniqueness** by Saxo and
returned by ``/port/v1/orders``); response ``OrderId`` or ``ErrorInfo``; errors such as ``PriceNotInTickSizeIncrements``,
``TooFarFromMarket`` and ``TradeNotCompleted`` (**execution status uncertain**); PATCH needs the whole order structure plus
``OrderId``; DELETE ``/trade/v2/orders/{OrderIds}?AccountKey=``; identical order POST/PATCH within 15 seconds gets HTTP 409 unless an
``x-request-id`` header is supplied; limits **120 requests/minute per session per service group and 1 order/second per session**,
429 with ``X-RateLimit-*`` headers; ``/port/v1/orders/me`` lists working orders; ``/port/v1/netpositions/me`` (Amount,
AverageOpenPrice); ``/cs/v1/audit/orderactivities`` exists.

Instrument reference lookups are not used: the caller supplies each tradable as a :class:`SaxoSymbol` (uic, asset type, tick, lot,
expiry).  Everything about response field names that the pages did not show is UNVERIFIED.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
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
    TransientError,
)
from bot.brokers.http import RestClient
from bot.brokers.ratelimit import RateLimiter, RateSpec
from bot.brokers.restbase import RestBrokerAdapter
from bot.brokers.timeparse import utc_from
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

__all__ = ["SaxoAdapter", "SaxoSymbol"]

SIM_URL, LIVE_URL = (
    "https://gateway.saxobank.com/sim/openapi",
    "https://gateway.saxobank.com/openapi",
)
_TYPE = {
    OrderType.MARKET: "Market",
    OrderType.LIMIT: "Limit",
    OrderType.STOP: "Stop",
    OrderType.STOP_LIMIT: "StopLimit",
}
_TYPE_BACK = {v: k for k, v in _TYPE.items()}
_DURATION = {
    TimeInForce.DAY: "DayOrder",
    TimeInForce.GTC: "GoodTillCancel",
    TimeInForce.IOC: "ImmediateOrCancel",
    TimeInForce.FOK: "FillOrKill",
}
_DURATION_BACK = {v: k for k, v in _DURATION.items()}
_HORIZON = {
    Timeframe.M1: 1,
    Timeframe.M5: 5,
    Timeframe.M15: 15,
    Timeframe.M30: 30,
    Timeframe.H1: 60,
    Timeframe.H4: 240,
    Timeframe.D1: 1440,
}
_AUTH_CODES = {"InvalidToken", "Unauthorized", "AuthorizationFailed"}
_UNCERTAIN = {"TradeNotCompleted"}


@dataclass(frozen=True)
class SaxoSymbol:
    """One tradable, described by the caller (Saxo's instrument reference is not queried)."""

    uic: int
    asset_type: str  # Stock | FxSpot | ContractFutures
    symbol: str
    exchange: str  # MIC for stocks/futures, e.g. XNAS; FOREX for FX
    currency: str
    tick_size: Decimal | None = None
    lot_size: Decimal = Decimal(1)
    multiplier: Decimal = Decimal(1)
    expiry: date | None = None  # required for futures
    underlying: str | None = None


def status_for(raw: str, filled: Decimal) -> OrderStatus:  # noqa: PLR0911
    s = raw.strip().lower()
    if s in ("finalfill", "filled"):
        return OrderStatus.FILLED
    if s in ("cancelled", "canceled", "expired"):
        return OrderStatus.CANCELLED
    if s == "rejected":
        return OrderStatus.REJECTED
    if s == "fill":
        return OrderStatus.PARTIALLY_FILLED
    if s in ("placed", "pending"):
        return OrderStatus.SUBMITTING
    if s in ("working", "notworking"):
        return OrderStatus.PARTIALLY_FILLED if filled > 0 else OrderStatus.ACKNOWLEDGED
    return OrderStatus.UNKNOWN


class SaxoAdapter(RestBrokerAdapter):
    name = "saxo"
    capabilities = frozenset(
        {Capability.EQUITY, Capability.ETF, Capability.FX, Capability.FUTURES, Capability.SHORTING}
    )
    max_ref_length = 50  # documented ExternalReference limit

    def __init__(
        self,
        access_token: Secret,
        *,
        token_expires_at: datetime,
        symbols: Sequence[SaxoSymbol],
        paper: bool = True,
        account_id: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Clock | None = None,
        limiter: RateLimiter | None = None,
        poll_seconds: float = 2.0,
        guard_duplicates: bool = True,
    ) -> None:
        super().__init__(clock=clock, poll_seconds=poll_seconds, guard_duplicates=guard_duplicates)
        self.paper = paper
        self._token, self._expires = access_token, token_expires_at
        self._symbols, self._wanted_account = tuple(symbols), account_id
        self._client_key: str | None = None
        self._account_key: str | None = None
        self._account_id: str | None = None
        self._by_uic: dict[tuple[int, str], InstrumentSpec] = {}
        self._reported: set[str] = set()
        shared = limiter or RateLimiter(
            {"default": RateSpec(Decimal("1.5"), 10), "orders": RateSpec(Decimal("0.9"), 1)}
        )
        self._rest = RestClient(
            SIM_URL if paper else LIVE_URL,
            headers=lambda: {
                "Authorization": f"Bearer {self._token.reveal()}",
                "Accept": "application/json",
            },
            limiter=shared,
            error_mapper=self._map_error,
            signer=self._request_id,
            transport=transport,
        )

    # ------------------------------------------------------------------ plumbing
    @staticmethod
    def _request_id(method: str, path: str, body: str) -> dict[str, str]:
        """A request id derived from the body: a retry of the same order is the same request (idempotent), a new
        order (new ExternalReference) is not mistaken for a duplicate within Saxo's 15-second window."""
        if method in ("POST", "PATCH") and "/trade/v2/orders" in path:
            return {"x-request-id": hashlib.sha256(body.encode()).hexdigest()[:32]}
        return {}

    @staticmethod
    def _map_error(status: int, body: Any, text: str) -> AdapterError | None:
        code, message = str(status), text[:200]
        if isinstance(body, dict):
            info = body.get("ErrorInfo") or body
            code = str(info.get("ErrorCode") or body.get("ErrorCode") or code)
            message = str(info.get("Message") or body.get("Message") or message)
        if status == 401 or code in _AUTH_CODES:
            return AuthError(f"Saxo rejected the token: {message}")
        if status == 409:
            return OrderRejectedError(
                "an identical order was just submitted (15-second duplicate window)", "DUPLICATE"
            )
        if code in _UNCERTAIN:
            return AmbiguousError(f"Saxo says the trade may not be complete ({code}): {message}")
        if status in (400, 404, 422):
            return OrderRejectedError(message, code)
        return None

    def update_token(self, access_token: Secret, expires_at: datetime) -> None:
        """Called by the runner's OAuth refresh job (the adapter never sees the client secret)."""
        self._token, self._expires = access_token, expires_at

    @property
    def session_expires_at(self) -> datetime:
        return self._expires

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
    ) -> Any:
        if self._clock.now() >= self._expires:
            raise AuthError("the Saxo access token has expired: refresh it (update_token)")
        return await self._rest.request(
            method, path, json_body=body, params=params, endpoint=endpoint, mutating=mutating
        )

    def _acct(self) -> tuple[str, str, str]:
        if not (self._client_key and self._account_key and self._account_id):
            raise TransientError("saxo adapter has no account selected")
        return self._client_key, self._account_key, self._account_id

    # ------------------------------------------------------------------ session
    async def _login(self) -> None:
        client = await self._call("GET", "/port/v1/clients/me")
        accounts = (await self._call("GET", "/port/v1/accounts/me")).get("Data") or []
        active = [a for a in accounts if a.get("Active", True)]
        if self._wanted_account is None and len(active) > 1:
            raise AuthError(
                f"{len(active)} Saxo accounts are active: pass account_id= to choose one"
            )
        chosen = (
            next((a for a in active if a.get("AccountId") == self._wanted_account), None)
            if self._wanted_account
            else (active[0] if active else None)
        )
        if chosen is None:
            raise AuthError(
                "no active Saxo account found"
                + (f" with id {self._wanted_account}" if self._wanted_account else "")
            )
        self._client_key, self._account_key, self._account_id = (
            str(client["ClientKey"]),
            str(chosen["AccountKey"]),
            str(chosen["AccountId"]),
        )

    async def _ping(self) -> HealthStatus:
        await self._call("GET", "/port/v1/clients/me")
        return HealthStatus(
            ok=True,
            detail=f"Saxo {'sim' if self.paper else 'LIVE'} session valid",
            checked_at=self._clock.now(),
            session_expires_at=self.session_expires_at,
        )

    async def _account(self) -> AccountSummary:
        _, account_key, account_id = self._acct()
        d = await self._call(
            "GET",
            "/port/v1/balances",
            params={"AccountKey": account_key, "ClientKey": self._acct()[0]},
        )
        ccy = str(d.get("Currency", "USD"))
        total = to_decimal(d["TotalValue"])
        return AccountSummary(
            account_id=account_id,
            broker=self.name,
            equity=Money(amount=total, currency=ccy),
            cash=Money(amount=to_decimal(d.get("CashBalance") or total), currency=ccy),
            margin_used=Money(
                amount=to_decimal(d.get("MarginUsedByCurrentPositions") or 0), currency=ccy
            ),
            margin_available=Money(
                amount=max(ZERO, to_decimal(d.get("MarginAvailableForTrading") or 0)), currency=ccy
            ),
            as_of=self._clock.now(),
        )

    # ------------------------------------------------------------------ instruments
    async def _master(self) -> list[InstrumentSpec]:
        out, today = [], self._clock.now().date()
        for s in self._symbols:
            if s.asset_type == "FxSpot":
                ac = AssetClass.FX
            elif s.asset_type == "ContractFutures":
                ac = AssetClass.FUTURE
            elif s.asset_type == "Stock":
                ac = AssetClass.EQUITY
            else:
                raise AdapterError(f"asset type {s.asset_type} is not mapped")
            if ac is AssetClass.FUTURE and s.expiry is None:
                raise AdapterError(f"{s.symbol}: futures need an expiry")
            out.append(
                InstrumentSpec(
                    instrument=Instrument(
                        symbol=s.symbol,
                        exchange=s.exchange,
                        asset_class=ac,
                        currency=s.currency,
                        underlying=s.underlying if ac is AssetClass.FUTURE else None,
                        expiry=s.expiry if ac is AssetClass.FUTURE else None,
                    ),
                    tokens={"saxo": f"{s.uic}|{s.asset_type}"},
                    lot_size=s.lot_size,
                    multiplier=s.multiplier,
                    tick_table=TickTable.flat(str(s.tick_size)) if s.tick_size else None,
                    allows_short=True,
                    as_of=today,
                    source=self.name,
                )
            )
        self._by_uic = {
            (int(sp.tokens["saxo"].split("|")[0]), sp.tokens["saxo"].split("|")[1]): sp
            for sp in out
        }
        return out

    def _spec_for(self, uic: Any, asset_type: Any) -> InstrumentSpec | None:
        return self._by_uic.get((int(uic), str(asset_type)))

    @staticmethod
    def _venue(spec: InstrumentSpec) -> tuple[int, str]:
        uic, asset = spec.tokens["saxo"].split("|")
        return int(uic), asset

    # ------------------------------------------------------------------ positions / orders
    async def _positions(self) -> list[Position]:
        _, _, account_id = self._acct()
        out: list[Position] = []
        rows = (
            await self._call(
                "GET",
                "/port/v1/netpositions/me",
                params={"FieldGroups": "NetPositionBase,NetPositionView"},
            )
        ).get("Data") or []
        for r in rows:
            base, view = r["NetPositionBase"], r.get("NetPositionView") or {}
            qty = to_decimal(base["Amount"])
            if qty == 0 or base.get("AccountId") not in (None, account_id):
                continue
            spec = self._spec_for(base["Uic"], base["AssetType"])
            if spec is None:
                raise AdapterError(
                    f"position in Uic {base['Uic']} is not in the configured symbols"
                )
            out.append(
                Position(
                    instrument=spec.instrument,
                    quantity=qty,
                    avg_price=to_decimal(view.get("AverageOpenPrice") or 0),
                    mark_price=to_decimal(view["CurrentPrice"])
                    if view.get("CurrentPrice")
                    else None,
                    product=ProductType.MARGIN,
                    broker=self.name,
                    account_id=account_id,
                    updated_at=self._clock.now(),
                )
            )
        return out

    def _from_open(self, r: dict[str, Any]) -> BrokerOrder:
        qty, filled = to_decimal(r["Amount"]), to_decimal(r.get("FilledAmount") or 0)
        spec = self._spec_for(r["Uic"], r["AssetType"])
        ref = str(r["ExternalReference"]) if r.get("ExternalReference") else None
        otype = _TYPE_BACK.get(str(r.get("OpenOrderType") or r.get("OrderType")), OrderType.LIMIT)
        price = to_decimal(r["Price"]) if r.get("Price") is not None else None
        dur = (r.get("Duration") or r.get("OrderDuration") or {}).get("DurationType", "DayOrder")
        return BrokerOrder(
            client_order_id=ref,
            client_ref=ref,
            broker_order_id=str(r["OrderId"]),
            status=status_for(str(r.get("Status", "")), filled),
            instrument_key=spec.key if spec else f"UNKNOWN:{r['Uic']}",
            side=Side.BUY if r["BuySell"] == "Buy" else Side.SELL,
            order_type=otype,
            quantity=qty,
            filled_quantity=min(filled, qty),
            avg_fill_price=None,
            limit_price=price if otype in (OrderType.LIMIT, OrderType.STOP_LIMIT) else None,
            stop_price=price
            if otype is OrderType.STOP
            else (to_decimal(r["StopLimitPrice"]) if r.get("StopLimitPrice") is not None else None),
            time_in_force=_DURATION_BACK.get(dur, TimeInForce.DAY),
            reject_reason=None,
            updated_at=self._clock.now(),
            raw_status=str(r.get("Status", "")),
        )

    async def _working(self) -> list[dict[str, Any]]:
        return (await self._call("GET", "/port/v1/orders/me")).get("Data") or []

    async def _activities(self) -> list[dict[str, Any]]:
        client_key, account_key, _ = self._acct()
        start = self._clock.now().replace(hour=0, minute=0, second=0, microsecond=0)
        params = {
            "ClientKey": client_key,
            "AccountKey": account_key,
            "FromDateTime": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        return (await self._call("GET", "/cs/v1/audit/orderactivities", params=params)).get(
            "Data"
        ) or []

    async def _open_orders(self) -> list[BrokerOrder]:
        live = {OrderStatus.SUBMITTING, OrderStatus.ACKNOWLEDGED, OrderStatus.PARTIALLY_FILLED}
        return [o for o in (self._from_open(r) for r in await self._working()) if o.status in live]

    async def _order_by_ref(self, ref: str) -> BrokerOrder | None:
        for r in await self._working():
            if r.get("ExternalReference") == ref:
                return self._from_open(r)
        rows = [a for a in await self._activities() if a.get("ExternalReference") == ref]
        if not rows:
            return None
        rows.sort(key=lambda a: str(a.get("ActivityTime", "")))
        first, last = rows[0], rows[-1]
        fills = [a for a in rows if str(a.get("Status")) in ("Fill", "FinalFill")]
        filled = sum((to_decimal(a["FillAmount"]) for a in fills), ZERO)
        cost = sum(
            (to_decimal(a["FillAmount"]) * to_decimal(a["ExecutionPrice"]) for a in fills), ZERO
        )
        spec = self._spec_for(first["Uic"], first["AssetType"])
        qty = to_decimal(first["Amount"])
        status = status_for(str(last.get("Status", "")), filled)
        if filled >= qty > 0:
            status = OrderStatus.FILLED
        elif filled > 0 and status is OrderStatus.ACKNOWLEDGED:
            status = OrderStatus.PARTIALLY_FILLED
        otype = _TYPE_BACK.get(str(first.get("OrderType")), OrderType.LIMIT)
        return BrokerOrder(
            client_order_id=ref,
            client_ref=ref,
            broker_order_id=str(first["OrderId"]),
            status=status,
            instrument_key=spec.key if spec else f"UNKNOWN:{first['Uic']}",
            side=Side.BUY if first["BuySell"] == "Buy" else Side.SELL,
            order_type=otype,
            quantity=qty,
            filled_quantity=min(filled, qty),
            avg_fill_price=cost / filled if filled > 0 else None,
            limit_price=to_decimal(first["Price"])
            if first.get("Price") is not None and otype is OrderType.LIMIT
            else None,
            stop_price=None,
            time_in_force=TimeInForce.DAY,
            reject_reason=str(last.get("SubStatus")) if status is OrderStatus.REJECTED else None,
            updated_at=self._clock.now(),
            raw_status=str(last.get("Status", "")),
        )

    def _validate(self, req: OrderRequest) -> None:
        if req.order_type not in _TYPE or req.time_in_force not in _DURATION:
            raise OrderRejectedError(
                "order shape not mapped for Saxo (market/limit/stop/stop-limit; DAY/GTC/IOC/FOK)",
                "UNSUPPORTED",
            )
        if req.instrument.key not in self._specs:
            raise OrderRejectedError(
                f"{req.instrument.key} is not in the configured symbols", "UNKNOWN"
            )

    async def _place(self, req: OrderRequest, ref: str) -> OrderAck:
        _, account_key, _ = self._acct()
        spec = self._specs[req.instrument.key]
        uic, asset = self._venue(spec)
        body: dict[str, Any] = {
            "AccountKey": account_key,
            "Uic": uic,
            "AssetType": asset,
            "BuySell": "Buy" if req.side is Side.BUY else "Sell",
            "Amount": wire_number(req.quantity),
            "OrderType": _TYPE[req.order_type],
            "OrderDuration": {"DurationType": _DURATION[req.time_in_force]},
            "ManualOrder": False,
            "ExternalReference": ref,
        }
        if req.order_type is OrderType.LIMIT and req.limit_price is not None:
            body["OrderPrice"] = wire_number(req.limit_price)
        elif req.order_type is OrderType.STOP and req.stop_price is not None:
            body["OrderPrice"] = wire_number(req.stop_price)
        elif (
            req.order_type is OrderType.STOP_LIMIT
            and req.stop_price is not None
            and req.limit_price is not None
        ):
            body["OrderPrice"], body["StopLimitPrice"] = (
                wire_number(req.stop_price),
                wire_number(req.limit_price),
            )
        res = await self._call(
            "POST", "/trade/v2/orders", body=body, endpoint="orders", mutating=True
        )
        if not isinstance(res, dict) or not res.get("OrderId"):
            raise AmbiguousError("Saxo answered the order without an OrderId: the order may exist")
        return OrderAck(
            client_order_id=req.client_order_id,
            broker_order_id=str(res["OrderId"]),
            status=OrderStatus.ACKNOWLEDGED,
            received_at=self._clock.now(),
        )

    async def _modify(self, broker_order_id: str, changes: OrderChanges) -> OrderAck:
        _, account_key, _ = self._acct()
        row = next((r for r in await self._working() if str(r["OrderId"]) == broker_order_id), None)
        if row is None:
            raise OrderRejectedError("order is not working", "404")
        otype = str(row.get("OpenOrderType") or row.get("OrderType"))
        body: dict[str, Any] = {
            "AccountKey": account_key,
            "OrderId": broker_order_id,
            "AssetType": row["AssetType"],
            "Uic": row["Uic"],
            "BuySell": row["BuySell"],
            "OrderType": otype,
            "ManualOrder": False,
            "Amount": wire_number(changes.quantity)
            if changes.quantity is not None
            else wire_number(row["Amount"]),
            "OrderDuration": row.get("Duration")
            or row.get("OrderDuration")
            or {"DurationType": "DayOrder"},
        }
        price = (
            changes.stop_price
            if (otype in ("Stop", "StopLimit") and changes.stop_price is not None)
            else changes.limit_price
        )
        if otype == "StopLimit":
            body["OrderPrice"] = wire_number(
                changes.stop_price if changes.stop_price is not None else row["Price"]
            )
            body["StopLimitPrice"] = wire_number(
                changes.limit_price if changes.limit_price is not None else row["StopLimitPrice"]
            )
        elif otype != "Market":
            body["OrderPrice"] = wire_number(price if price is not None else row["Price"])
        await self._call("PATCH", "/trade/v2/orders", body=body, endpoint="orders", mutating=True)
        return OrderAck(
            client_order_id="",
            broker_order_id=broker_order_id,
            status=OrderStatus.ACKNOWLEDGED,
            received_at=self._clock.now(),
        )

    async def _cancel(self, broker_order_id: str) -> None:
        _, account_key, _ = self._acct()
        await self._call(
            "DELETE",
            f"/trade/v2/orders/{broker_order_id}",
            params={"AccountKey": account_key},
            endpoint="orders",
            mutating=True,
        )

    async def _fills(self, since: datetime) -> list[Fill]:
        out: list[Fill] = []
        for a in await self._activities():
            if str(a.get("Status")) not in ("Fill", "FinalFill"):
                continue
            when = utc_from(datetime.fromisoformat(str(a["ActivityTime"]).replace("Z", "+00:00")))
            spec = self._spec_for(a["Uic"], a["AssetType"])
            if spec is None or when < since:
                continue
            out.append(
                Fill(
                    fill_id=str(a["LogId"]),
                    broker=self.name,
                    client_order_id=str(a["ExternalReference"])
                    if a.get("ExternalReference")
                    else None,
                    broker_order_id=str(a["OrderId"]),
                    instrument_key=spec.key,
                    side=Side.BUY if a["BuySell"] == "Buy" else Side.SELL,
                    quantity=to_decimal(a["FillAmount"]),
                    price=to_decimal(a["ExecutionPrice"]),
                    exchange_ts=when,
                    receive_ts=self._clock.now(),
                )
            )
        return out

    # ------------------------------------------------------------------ data
    async def _quotes(self, instruments: Sequence[Instrument]) -> list[Quote]:
        by_asset: dict[str, list[int]] = {}
        for i in instruments:
            spec = self._specs.get(i.key)
            if spec is not None:
                uic, asset = self._venue(spec)
                by_asset.setdefault(asset, []).append(uic)
        now, out = self._clock.now(), []
        for asset, uics in by_asset.items():
            res = await self._call(
                "GET",
                "/trade/v1/infoprices/list",
                params={
                    "Uics": ",".join(map(str, uics)),
                    "AssetType": asset,
                    "FieldGroups": "Quote",
                },
            )
            for row in res.get("Data") or []:
                spec = self._spec_for(row["Uic"], row.get("AssetType", asset))
                q = row.get("Quote") or {}
                if spec is None or q.get("Bid") is None or q.get("Ask") is None:
                    continue  # no market data right now: never invent a price
                out.append(
                    Quote(
                        instrument_key=spec.key,
                        bid=to_decimal(q["Bid"]),
                        ask=to_decimal(q["Ask"]),
                        last=to_decimal(q["Mid"]) if q.get("Mid") is not None else None,
                        bid_size=None,
                        ask_size=None,
                        exchange_ts=datetime.fromisoformat(
                            str(row["LastUpdated"]).replace("Z", "+00:00")
                        ).astimezone(UTC)
                        if row.get("LastUpdated")
                        else now,
                        receive_ts=now,
                    )
                )
        return out

    async def _bars(
        self, inst: Instrument, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        horizon = _HORIZON.get(tf)
        if horizon is None:
            raise AdapterError(f"Saxo charts do not offer {tf.value} bars here")
        uic, asset = self._venue(self._specs[inst.key])
        res = await self._call(
            "GET",
            "/chart/v1/charts",
            params={
                "Uic": uic,
                "AssetType": asset,
                "Horizon": horizon,
                "Mode": "UpTo",
                "Time": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "Count": 1200,
            },
        )
        now, bars = self._clock.now(), []
        for c in res.get("Data") or []:
            when = utc_from(datetime.fromisoformat(str(c["Time"]).replace("Z", "+00:00")))
            if when < start:
                continue
            bars.append(
                Bar(
                    instrument_key=inst.key,
                    timeframe=tf,
                    open=to_decimal(c["Open"]),
                    high=to_decimal(c["High"]),
                    low=to_decimal(c["Low"]),
                    close=to_decimal(c["Close"]),
                    volume=to_decimal(c.get("Volume") or 0),
                    exchange_ts=when,
                    receive_ts=now,
                )
            )
        return sorted(bars, key=lambda b: b.exchange_ts)
