"""Tradovate adapter (CME-group futures through Tradovate; demo and live).

Docs read 2026-10-02 (partner.tradovate.com: place-order, modify-order, cancel-order, order/orderVersion/fill/command/executionReport/
position/account/contract/product/contractMaturity lists, cash balance snapshot, access-token-request, renew-access-token,
rate-limits, penalty-tickets).  Confirmed there: base ``https://{demo|live}.tradovateapi.com/v1``; ``Authorization: Bearer``;
**access tokens expire after 80 minutes** and are renewed with ``GET /auth/renewaccesstoken`` (15/hour); at most two concurrent
sessions; ``POST /order/placeorder`` (``accountSpec``, ``accountId``, ``clOrdId``, ``action`` Buy/Sell, ``symbol``, ``orderQty``,
``orderType``, ``price``, ``stopPrice``, ``timeInForce`` Day/GTC/IOC/FOK/GTD, ``isAutomated``) returning ``failureReason`` /
``failureText`` / ``orderId``; modify and cancel return a CommandResult; order state is spread over entities: ``order`` (ordStatus
Canceled, Completed, Expired, Filled, PendingCancel, PendingNew, PendingReplace, Rejected, Suspended, Unknown, Working),
``orderVersion`` (quantity, type, prices), ``command`` (carries ``clOrdId`` and ``orderId``), ``fill`` (id, orderId, qty, price,
active); ``position`` (``netPos``, ``netPrice``); cash-balance snapshot (``netLiq``, ``totalCashValue``, ``initialMargin``);
contracts by ``contract/find?name=``, ``product/find?name=`` (``tickSize``, ``valuePerPoint``), ``contractMaturity/item``
(``expirationDate``); user limit 5,000 requests/hour; **endpoint-level limits answer HTTP 200 with a penalty ticket**
(``p-ticket``, ``p-time``, ``p-captcha``) which must be inspected on every response.

Quotes and chart history are websocket-only: they come from the market-data socket (``bot/brokers/tradovate/md.py``, docs read
2026-10-03), authorised with the market-data token when given, else the access token.  UNVERIFIED items: docs/brokers/tradovate.md.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from datetime import datetime, timedelta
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
from bot.brokers.ratelimit import RateLimiter, RateSpec
from bot.brokers.restbase import RestBrokerAdapter
from bot.brokers.timeparse import utc_from
from bot.brokers.tradovate.md import MD_URL, TradovateMarketData, WsConnect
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

__all__ = ["TradovateAdapter"]

DEMO_URL, LIVE_URL = "https://demo.tradovateapi.com", "https://live.tradovateapi.com"
_P = "/v1"
RENEW_BEFORE = timedelta(minutes=10)
_TYPE = {
    OrderType.MARKET: "Market",
    OrderType.LIMIT: "Limit",
    OrderType.STOP: "Stop",
    OrderType.STOP_LIMIT: "StopLimit",
}
_TYPE_BACK = {v: k for k, v in _TYPE.items()}
_TIF = {
    TimeInForce.DAY: "Day",
    TimeInForce.GTC: "GTC",
    TimeInForce.IOC: "IOC",
    TimeInForce.FOK: "FOK",
}
_TIF_BACK = {v: k for k, v in _TIF.items()}
_AMBIGUOUS = {"RiskCheckTimeout", "UnknownReason", "OtherExecutionRelated"}
_WORKING = {"Working", "PendingReplace", "PendingCancel", "Suspended"}


def status_for(raw: str, filled: Decimal, quantity: Decimal) -> OrderStatus:
    if raw == "Filled" or (raw == "Completed" and filled >= quantity > 0):
        return OrderStatus.FILLED
    if raw in ("Canceled", "Expired"):
        return OrderStatus.CANCELLED
    if raw == "Rejected":
        return OrderStatus.REJECTED
    if raw == "PendingNew":
        return OrderStatus.SUBMITTING
    if raw in _WORKING:
        return OrderStatus.PARTIALLY_FILLED if filled > 0 else OrderStatus.ACKNOWLEDGED
    return OrderStatus.UNKNOWN  # Unknown, an unfinished "Completed", anything new: ask, never guess


def parse_time(value: str) -> datetime:
    return utc_from(datetime.fromisoformat(value.replace("Z", "+00:00")))


class TradovateAdapter(RestBrokerAdapter):
    name = "tradovate"
    capabilities = frozenset({Capability.FUTURES, Capability.SHORTING})
    max_ref_length = 40  # clOrdId limit not documented (UNVERIFIED)

    def __init__(
        self,
        access_token: Secret,
        *,
        token_expires_at: datetime,
        symbols: Mapping[str, str],
        account_name: str | None = None,
        paper: bool = True,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Clock | None = None,
        limiter: RateLimiter | None = None,
        poll_seconds: float = 3.0,
        guard_duplicates: bool = True,
        md_access_token: Secret | None = None,
        md_connect: WsConnect | None = None,
        md_url: str = MD_URL,
    ) -> None:
        super().__init__(clock=clock, poll_seconds=poll_seconds, guard_duplicates=guard_duplicates)
        self.paper = paper
        self._token, self._expires = access_token, token_expires_at
        self._symbols = dict(symbols)  # contract name -> MIC (e.g. "ESZ6": "XCME")
        self._account_name = account_name
        self._account_id: int | None = None
        self._account_spec: str | None = None
        self._contracts: dict[int, InstrumentSpec] = {}
        self._renew_lock = asyncio.Lock()
        self._md_token = md_access_token
        self._md = TradovateMarketData(
            self._md_token_value,
            clock=self._clock,
            url=md_url,
            connect=md_connect,
        )
        shared = limiter or RateLimiter(
            {
                "default": RateSpec(Decimal("1.2"), 8),
                "orders": RateSpec(Decimal("1.2"), 8),
                "auth": RateSpec(Decimal("0.004"), 1),  # 15/hour documented for renewal
            }
        )
        self._rest = RestClient(
            LIVE_URL if not paper else DEMO_URL,
            headers=lambda: {
                "Authorization": f"Bearer {self._token.reveal()}",
                "Accept": "application/json",
            },
            limiter=shared,
            transport=transport,
        )

    # ------------------------------------------------------------------ session
    @property
    def session_expires_at(self) -> datetime:
        return self._expires

    async def aclose(self) -> None:
        self._connected = False
        await self._rest.aclose()

    async def _renew_if_needed(self) -> None:
        if self._expires - self._clock.now() > RENEW_BEFORE:
            return
        async with self._renew_lock:
            if self._expires - self._clock.now() > RENEW_BEFORE:
                return
            if self._clock.now() >= self._expires:
                raise AuthError(
                    "the Tradovate access token has expired (80-minute lifetime): log in again"
                )
            res = await self._rest.request("GET", f"{_P}/auth/renewaccesstoken", endpoint="auth")
            if not isinstance(res, dict) or not res.get("accessToken") or res.get("errorText"):
                raise AuthError(
                    f"Tradovate token renewal failed: {(res or {}).get('errorText') if isinstance(res, dict) else res}"
                )
            self._token = Secret(str(res["accessToken"]))
            self._expires = parse_time(str(res["expirationTime"]))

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
        await self._renew_if_needed()
        res = await self._rest.request(
            method,
            f"{_P}{path}",
            json_body=body,
            params=params,
            endpoint=endpoint,
            mutating=mutating,
        )
        if isinstance(res, dict) and ("p-ticket" in res or "p-time" in res):
            wait = (
                timedelta(hours=1)
                if res.get("p-captcha")
                else timedelta(seconds=float(res.get("p-time") or 1))
            )
            raise RateLimitError(
                f"Tradovate penalty ticket: {res.get('p-message', 'rate limited')}", wait
            )
        return res

    async def _login(self) -> None:
        await self._renew_if_needed()
        accounts = await self._call("GET", "/account/list")
        live = [a for a in accounts or [] if not a.get("closed")]
        if self._account_name is None and len(live) > 1:
            raise AuthError(
                f"{len(live)} Tradovate accounts are open: pass account_name= to choose one"
            )
        chosen = (
            next((a for a in live if a["name"] == self._account_name), None)
            if self._account_name
            else (live[0] if live else None)
        )
        if chosen is None:
            raise AuthError(
                "no open Tradovate account found"
                + (f" named {self._account_name}" if self._account_name else "")
            )
        self._account_id, self._account_spec = int(chosen["id"]), str(chosen["name"])

    async def _ping(self) -> HealthStatus:
        await self._call("GET", "/account/list")
        return HealthStatus(
            ok=True,
            detail=f"Tradovate {'demo' if self.paper else 'LIVE'} session valid",
            checked_at=self._clock.now(),
            session_expires_at=self.session_expires_at,
        )

    def _acct(self) -> tuple[int, str]:
        if self._account_id is None or self._account_spec is None:
            raise TransientError("tradovate adapter has no account selected")
        return self._account_id, self._account_spec

    async def _account(self) -> AccountSummary:
        account_id, spec = self._acct()
        d = await self._call(
            "POST", "/cashBalance/getcashbalancesnapshot", body={"accountId": account_id}
        )
        if not isinstance(d, dict) or d.get("errorText"):
            raise AdapterError(
                f"Tradovate cash balance failed: {(d or {}).get('errorText') if isinstance(d, dict) else d}"
            )
        net, used = to_decimal(d["netLiq"]), to_decimal(d.get("initialMargin") or 0)
        return AccountSummary(
            account_id=spec,
            broker=self.name,
            equity=Money(amount=net, currency="USD"),
            cash=Money(amount=to_decimal(d.get("totalCashValue") or net), currency="USD"),
            margin_used=Money(amount=used, currency="USD"),
            margin_available=Money(amount=max(ZERO, net - used), currency="USD"),
            as_of=self._clock.now(),
        )

    # ------------------------------------------------------------------ instruments
    async def _master(self) -> list[InstrumentSpec]:
        out: list[InstrumentSpec] = []
        today = self._clock.now().date()
        for name, mic in self._symbols.items():
            contract = await self._call("GET", "/contract/find", params={"name": name})
            if not isinstance(contract, dict) or not contract.get("id"):
                raise AdapterError(f"Tradovate does not know the contract {name}")
            maturity = await self._call(
                "GET", "/contractMaturity/item", params={"id": contract["contractMaturityId"]}
            )
            product = await self._call(
                "GET", "/product/find", params={"name": name[:-2]}
            )  # root = name without month/year
            expiry = parse_time(str(maturity["expirationDate"])).date()
            tick = to_decimal(product["tickSize"])
            out.append(
                InstrumentSpec(
                    instrument=Instrument(
                        symbol=name,
                        exchange=mic,
                        asset_class=AssetClass.FUTURE,
                        currency="USD",
                        underlying=name[:-2],
                        expiry=expiry,
                    ),
                    name=str(contract.get("name", name)),
                    tokens={"tradovate": f"{contract['id']}|{name}"},
                    multiplier=to_decimal(product["valuePerPoint"]),
                    tick_table=TickTable.flat(str(tick)) if tick > 0 else None,
                    allows_short=True,
                    as_of=today,
                    source=self.name,
                )
            )
        self._contracts = {int(s.tokens["tradovate"].split("|")[0]): s for s in out}
        return out

    # ------------------------------------------------------------------ positions / orders
    async def _positions(self) -> list[Position]:
        account_id, spec_name = self._acct()
        out: list[Position] = []
        for r in (await self._call("GET", "/position/list")) or []:
            qty = to_decimal(r["netPos"])
            if qty == 0 or int(r["accountId"]) != account_id:
                continue
            spec = self._contracts.get(int(r["contractId"]))
            if spec is None:
                raise AdapterError(
                    f"position in contract {r['contractId']} is not in the configured symbols"
                )
            out.append(
                Position(
                    instrument=spec.instrument,
                    quantity=qty,
                    avg_price=to_decimal(r.get("netPrice") or 0),
                    mark_price=None,
                    product=ProductType.MARGIN,
                    broker=self.name,
                    account_id=spec_name,
                    updated_at=self._clock.now(),
                )
            )
        return out

    async def _snapshot(self) -> list[BrokerOrder]:
        """Join order + latest orderVersion + New command (for ``clOrdId``) + active fills into BrokerOrders."""
        orders = (await self._call("GET", "/order/list")) or []
        versions: dict[int, dict[str, Any]] = {}
        for v in (await self._call("GET", "/orderVersion/list")) or []:
            oid = int(v["orderId"])
            if oid not in versions or int(v.get("id", 0)) > int(versions[oid].get("id", 0)):
                versions[oid] = v
        refs: dict[int, str] = {}
        for c in (await self._call("GET", "/command/list")) or []:
            if c.get("clOrdId") and c.get("commandType") == "New":
                refs[int(c["orderId"])] = str(c["clOrdId"])
        filled: dict[int, tuple[Decimal, Decimal]] = {}
        for f in (await self._call("GET", "/fill/list")) or []:
            if f.get("active", True):
                qty, cost = filled.get(int(f["orderId"]), (ZERO, ZERO))
                filled[int(f["orderId"])] = (
                    qty + to_decimal(f["qty"]),
                    cost + to_decimal(f["qty"]) * to_decimal(f["price"]),
                )
        out: list[BrokerOrder] = []
        for o in orders:
            oid = int(o["id"])
            v = versions.get(oid)
            spec = self._contracts.get(int(o.get("contractId", 0)))
            if v is None or spec is None or int(o["accountId"]) != self._acct()[0]:
                continue
            qty = to_decimal(v["orderQty"])
            fqty, fcost = filled.get(oid, (ZERO, ZERO))
            otype = _TYPE_BACK.get(str(v["orderType"]), OrderType.LIMIT)
            ref = refs.get(oid)
            out.append(
                BrokerOrder(
                    client_order_id=ref,
                    client_ref=ref,
                    broker_order_id=str(oid),
                    status=status_for(str(o["ordStatus"]), fqty, qty),
                    instrument_key=spec.key,
                    side=Side.BUY if o["action"] == "Buy" else Side.SELL,
                    order_type=otype,
                    quantity=qty,
                    filled_quantity=min(fqty, qty),
                    avg_fill_price=fcost / fqty if fqty > 0 else None,
                    limit_price=to_decimal(v["price"])
                    if v.get("price") is not None
                    and otype in (OrderType.LIMIT, OrderType.STOP_LIMIT)
                    else None,
                    stop_price=to_decimal(v["stopPrice"])
                    if v.get("stopPrice") is not None
                    else None,
                    time_in_force=_TIF_BACK.get(str(v.get("timeInForce", "Day")), TimeInForce.DAY),
                    reject_reason=None,
                    updated_at=parse_time(str(o["timestamp"]))
                    if o.get("timestamp")
                    else self._clock.now(),
                    raw_status=str(o["ordStatus"]),
                )
            )
        return out

    async def _open_orders(self) -> list[BrokerOrder]:
        live = {OrderStatus.SUBMITTING, OrderStatus.ACKNOWLEDGED, OrderStatus.PARTIALLY_FILLED}
        return [o for o in await self._snapshot() if o.status in live]

    async def _order_by_ref(self, ref: str) -> BrokerOrder | None:
        # A command may exist before its order shows up in the order list: that is "not known yet", not "absent".
        commands = (await self._call("GET", "/command/list")) or []
        known = {
            int(c["orderId"])
            for c in commands
            if c.get("clOrdId") == ref and c.get("commandType") == "New"
        }
        if not known:
            return None
        for o in await self._snapshot():
            if o.broker_order_id is not None and int(o.broker_order_id) in known:
                return o
        raise AmbiguousError(f"command for {ref} exists but its order is not visible yet")

    def _validate(self, req: OrderRequest) -> None:
        if req.order_type not in _TYPE or req.time_in_force not in _TIF:
            raise OrderRejectedError(
                "order shape not mapped for Tradovate (market/limit/stop/stop-limit; DAY/GTC/IOC/FOK)",
                "UNSUPPORTED",
            )
        if req.instrument.symbol not in self._symbols:
            raise OrderRejectedError(
                f"{req.instrument.symbol} is not in the configured contract list", "UNKNOWN"
            )
        if req.quantity != req.quantity.to_integral_value():
            raise OrderRejectedError("futures orders are whole contracts", "UNSUPPORTED")

    def _result(self, res: Any, *, what: str) -> dict[str, Any]:
        if not isinstance(res, dict):
            raise AmbiguousError(f"Tradovate returned a non-JSON answer to {what}")
        reason = str(res.get("failureReason") or "Success")
        if reason == "Success":
            return res
        text = str(res.get("failureText") or reason)
        if reason == "Unauthorized":
            raise AuthError(f"Tradovate refused {what}: {text}")
        if reason in _AMBIGUOUS:
            raise AmbiguousError(f"Tradovate said {reason} to {what}: {text}; the order may exist")
        raise OrderRejectedError(text, reason)

    async def _place(self, req: OrderRequest, ref: str) -> OrderAck:
        account_id, spec_name = self._acct()
        body: dict[str, Any] = {
            "accountSpec": spec_name,
            "accountId": account_id,
            "clOrdId": ref,
            "action": "Buy" if req.side is Side.BUY else "Sell",
            "symbol": req.instrument.symbol,
            "orderQty": int(req.quantity),
            "orderType": _TYPE[req.order_type],
            "timeInForce": _TIF[req.time_in_force],
            "isAutomated": True,  # exchange rule: algorithmic orders must be flagged
        }
        if req.limit_price is not None:
            body["price"] = wire_number(req.limit_price)
        if req.stop_price is not None:
            body["stopPrice"] = wire_number(req.stop_price)
        res = self._result(
            await self._call(
                "POST", "/order/placeorder", body=body, endpoint="orders", mutating=True
            ),
            what="the order",
        )
        if not res.get("orderId"):
            raise AmbiguousError(
                "Tradovate answered Success without an orderId: the order may exist"
            )
        return OrderAck(
            client_order_id=req.client_order_id,
            broker_order_id=str(res["orderId"]),
            status=OrderStatus.ACKNOWLEDGED,
            received_at=self._clock.now(),
        )

    async def _modify(self, broker_order_id: str, changes: OrderChanges) -> OrderAck:
        current = next(
            (o for o in await self._snapshot() if o.broker_order_id == broker_order_id), None
        )
        if current is None:
            raise OrderRejectedError("order not found", "404")
        body: dict[str, Any] = {
            "orderId": int(broker_order_id),
            "orderQty": int(changes.quantity if changes.quantity is not None else current.quantity),
            "orderType": _TYPE[current.order_type],
            "timeInForce": _TIF.get(current.time_in_force or TimeInForce.DAY, "Day"),
            "isAutomated": True,
        }
        limit = changes.limit_price if changes.limit_price is not None else current.limit_price
        stop = changes.stop_price if changes.stop_price is not None else current.stop_price
        if limit is not None:
            body["price"] = wire_number(limit)
        if stop is not None:
            body["stopPrice"] = wire_number(stop)
        self._result(
            await self._call(
                "POST", "/order/modifyorder", body=body, endpoint="orders", mutating=True
            ),
            what="the modify",
        )
        return OrderAck(
            client_order_id="",
            broker_order_id=broker_order_id,
            status=OrderStatus.ACKNOWLEDGED,
            received_at=self._clock.now(),
        )

    async def _cancel(self, broker_order_id: str) -> None:
        self._result(
            await self._call(
                "POST",
                "/order/cancelorder",
                body={"orderId": int(broker_order_id), "isAutomated": True},
                endpoint="orders",
                mutating=True,
            ),
            what="the cancel",
        )

    async def _fills(self, since: datetime) -> list[Fill]:
        refs: dict[int, str] = {}
        for c in (await self._call("GET", "/command/list")) or []:
            if c.get("clOrdId") and c.get("commandType") == "New":
                refs[int(c["orderId"])] = str(c["clOrdId"])
        out: list[Fill] = []
        for f in (await self._call("GET", "/fill/list")) or []:
            when = parse_time(str(f["timestamp"]))
            spec = self._contracts.get(int(f["contractId"]))
            if spec is None or not f.get("active", True) or when < since:
                continue
            out.append(
                Fill(
                    fill_id=str(f["id"]),
                    broker=self.name,
                    client_order_id=refs.get(int(f["orderId"])),
                    broker_order_id=str(f["orderId"]),
                    instrument_key=spec.key,
                    side=Side.BUY if f["action"] == "Buy" else Side.SELL,
                    quantity=to_decimal(f["qty"]),
                    price=to_decimal(f["price"]),
                    exchange_ts=when,
                    receive_ts=self._clock.now(),
                )
            )
        return out

    # ------------------------------------------------------------------ market data (websocket)
    def _md_token_value(self) -> str:
        return (self._md_token or self._token).reveal()

    async def _bars(
        self, inst: Instrument, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        await self._renew_if_needed()
        return await self._md.bars(inst.symbol, inst.key, tf, start, end)

    async def stream_quotes(self, instruments: list[Instrument]) -> AsyncIterator[Quote]:
        self._require()
        await self._renew_if_needed()
        names = {i.symbol: i.key for i in instruments}
        contract_keys = {cid: spec.key for cid, spec in self._contracts.items()}
        async for quote in self._md.quotes(names, contract_keys):
            yield quote
