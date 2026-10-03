"""A stateful fake of the Tradovate REST API (documented entities and endpoints)."""

from __future__ import annotations

import itertools
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import httpx

NOW = datetime(2026, 10, 1, 14, 0, tzinfo=UTC)
ACCOUNT_ID, ACCOUNT_NAME, CONTRACT_ID = 1001, "DEMO1001", 777
TICK = D("0.25")


def stamp(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def jr(body: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=body)


class FakeTradovate:
    def __init__(self, token: str = "tv-token-1") -> None:
        self.token = token
        self.quote = (D("5499.75"), D("5500.00"))
        self.orders: list[dict[str, Any]] = []
        self.versions: list[dict[str, Any]] = []
        self.commands: list[dict[str, Any]] = []
        self.fills: list[dict[str, Any]] = []
        self.position = {"netPos": 0, "netPrice": D(0)}
        self.calls: list[tuple[str, str]] = []
        self.bodies: list[dict[str, Any]] = []
        self.fail_next: list[httpx.Response | Exception] = []
        self.fail_only: str | None = None
        self.accept_then_drop = False
        self.renewals = 0
        self._ids = itertools.count(1)
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:  # noqa: PLR0911, PLR0912
        method, path = request.method, request.url.path
        self.calls.append((method, path))
        if self.fail_next and (
            self.fail_only is None or f"{method} {path}".startswith(self.fail_only)
        ):
            scripted = self.fail_next.pop(0)
            if isinstance(scripted, Exception):
                raise scripted
            return scripted
        if request.headers.get("Authorization") != f"Bearer {self.token}":
            return httpx.Response(401, json={"errorText": "Access is denied"})
        body = json.loads(request.content) if request.content else {}
        self.bodies.append(body)
        q = dict(request.url.params)
        p = path.removeprefix("/v1")
        if p == "/auth/renewaccesstoken":
            self.renewals += 1
            self.token = f"tv-token-{self.renewals + 1}"
            return jr(
                {
                    "accessToken": self.token,
                    "expirationTime": stamp(NOW + timedelta(minutes=80)),
                    "userId": 1,
                    "name": "u",
                }
            )
        if p == "/account/list":
            return jr(
                [
                    {"id": 999, "name": "OLD", "closed": True},
                    {"id": ACCOUNT_ID, "name": ACCOUNT_NAME, "closed": False},
                ]
            )
        if p == "/cashBalance/getcashbalancesnapshot":
            return jr(
                {
                    "totalCashValue": 49000.5,
                    "netLiq": 50000.75,
                    "initialMargin": 1000.25,
                    "maintenanceMargin": 900,
                }
            )
        if p == "/contract/find":
            return (
                jr({"id": CONTRACT_ID, "name": q["name"], "contractMaturityId": 55})
                if q["name"] == "ESZ6"
                else httpx.Response(404)
            )
        if p == "/contractMaturity/item":
            return jr(
                {
                    "id": 55,
                    "productId": 3,
                    "expirationMonth": 202612,
                    "expirationDate": "2026-12-18T14:30:00.000Z",
                    "isFront": True,
                }
            )
        if p == "/product/find":
            return jr(
                {
                    "name": q["name"],
                    "tickSize": 0.25,
                    "valuePerPoint": 50.0,
                    "currencyId": 1,
                    "contractGroupId": 2,
                }
            )
        if p == "/position/list":
            return jr(
                [
                    {
                        "id": 1,
                        "accountId": ACCOUNT_ID,
                        "contractId": CONTRACT_ID,
                        "netPos": self.position["netPos"],
                        "netPrice": float(self.position["netPrice"]),
                    }
                ]
            )
        if p == "/order/list":
            return jr(self.orders)
        if p == "/orderVersion/list":
            return jr(self.versions)
        if p == "/command/list":
            return jr(self.commands)
        if p == "/fill/list":
            return jr(self.fills)
        if p == "/order/placeorder":
            return self._place(body)
        if p == "/order/modifyorder":
            return self._modify(body)
        if p == "/order/cancelorder":
            return self._cancel(body["orderId"])
        return httpx.Response(404)

    def _place(self, b: dict[str, Any]) -> httpx.Response:
        if (
            b["accountId"] != ACCOUNT_ID
            or b["accountSpec"] != ACCOUNT_NAME
            or not b.get("isAutomated")
        ):
            return jr(
                {
                    "failureReason": "Unauthorized",
                    "failureText": "bad account or missing isAutomated",
                }
            )
        if b["symbol"] != "ESZ6":
            return jr({"failureReason": "InvalidContract", "failureText": "unknown symbol"})
        if "price" in b and D(str(b["price"])) % TICK != 0:
            return jr({"failureReason": "InvalidPrice", "failureText": "off tick"})
        oid = next(self._ids) + 5000
        self.orders.append(
            {
                "id": oid,
                "accountId": ACCOUNT_ID,
                "contractId": CONTRACT_ID,
                "timestamp": stamp(NOW),
                "action": b["action"],
                "ordStatus": "Working",
                "admin": False,
            }
        )
        self.versions.append(
            {
                "id": oid + 100,
                "orderId": oid,
                "orderQty": b["orderQty"],
                "orderType": b["orderType"],
                "price": b.get("price"),
                "stopPrice": b.get("stopPrice"),
                "timeInForce": b.get("timeInForce", "Day"),
            }
        )
        self.commands.append(
            {
                "id": oid + 200,
                "orderId": oid,
                "clOrdId": b["clOrdId"],
                "commandType": "New",
                "commandStatus": "AtExecution",
                "timestamp": stamp(NOW),
            }
        )
        self._match(oid)
        if self.accept_then_drop:
            self.accept_then_drop = False
            raise httpx.ReadTimeout("response lost")
        return jr({"failureReason": "Success", "orderId": oid})

    def _order(self, oid: int) -> dict[str, Any]:
        return next(o for o in self.orders if o["id"] == oid)

    def _version(self, oid: int) -> dict[str, Any]:
        return max((v for v in self.versions if v["orderId"] == oid), key=lambda v: v["id"])

    def _match(self, oid: int) -> None:
        o, v = self._order(oid), self._version(oid)
        bid, ask = self.quote
        buy = o["action"] == "Buy"
        price = D(str(v["price"])) if v.get("price") is not None else None
        marketable = v["orderType"] == "Market" or (
            v["orderType"] == "Limit"
            and price is not None
            and (price >= ask if buy else price <= bid)
        )
        if marketable and o["ordStatus"] == "Working":
            self.fill(oid, v["orderQty"], ask if buy else bid)

    def fill(self, oid: int, qty: int, px: D) -> None:
        o, v = self._order(oid), self._version(oid)
        buy = o["action"] == "Buy"
        self.fills.append(
            {
                "id": 9000 + len(self.fills),
                "orderId": oid,
                "contractId": CONTRACT_ID,
                "timestamp": stamp(NOW),
                "action": o["action"],
                "qty": qty,
                "price": float(px),
                "active": True,
                "finallyPaired": 0,
            }
        )
        self.position["netPos"] += qty if buy else -qty
        self.position["netPrice"] = px
        done = sum(f["qty"] for f in self.fills if f["orderId"] == oid)
        o["ordStatus"] = "Filled" if done >= v["orderQty"] else "Working"

    def _modify(self, b: dict[str, Any]) -> httpx.Response:
        o = next((x for x in self.orders if x["id"] == b["orderId"]), None)
        if o is None or o["ordStatus"] != "Working":
            return jr({"failureReason": "TooLate", "failureText": "order cannot be modified"})
        self.versions.append(
            {
                "id": max(v["id"] for v in self.versions) + 1,
                "orderId": o["id"],
                "orderQty": b["orderQty"],
                "orderType": b["orderType"],
                "price": b.get("price"),
                "stopPrice": b.get("stopPrice"),
                "timeInForce": b.get("timeInForce", "Day"),
            }
        )
        self._match(o["id"])
        return jr({"failureReason": "Success", "commandId": 1})

    def _cancel(self, oid: int) -> httpx.Response:
        o = next((x for x in self.orders if x["id"] == oid), None)
        if o is None or o["ordStatus"] != "Working":
            return jr({"failureReason": "TooLate", "failureText": "order is not working"})
        o["ordStatus"] = "Canceled"
        return jr({"failureReason": "Success", "commandId": 2})


class FakeMarketDataSocket:
    """The Tradovate market-data WebSocket protocol, as documented: ``o`` on open, ``authorize``, then
    ``endpoint\\nid\\n\\nbody`` requests answered with ``a[...]`` frames."""

    def __init__(self, owner: FakeTradovate) -> None:
        import asyncio  # noqa: PLC0415

        self.owner = owner
        self.inbox: asyncio.Queue[str] = asyncio.Queue()
        self.inbox.put_nowait("o")
        self.sent: list[str] = []
        self.closed = False
        self.authorised = False

    def push(self, *items: dict[str, Any]) -> None:
        self.inbox.put_nowait("a" + json.dumps(list(items), default=str))

    async def send(self, message: str) -> None:
        self.sent.append(message)
        if message == "[]":
            return
        endpoint, rid, _, body = message.split("\n", 3)
        i = int(rid)
        if endpoint == "authorize":
            self.authorised = body == self.owner.md_token
            self.push(
                {
                    "s": 200 if self.authorised else 401,
                    "i": i,
                    "d": "" if self.authorised else "Access denied",
                }
            )
            return
        if not self.authorised:
            self.push({"s": 401, "i": i, "d": "not authorised"})
            return
        req = json.loads(body) if body else {}
        if endpoint == "md/getChart":
            self.owner.chart_requests.append(req)
            self.push({"s": 200, "i": i, "d": {"historicalId": 32, "realtimeId": 31}})
            bars = [
                {"timestamp": stamp(t), "open": float(o), "high": float(h), "low": float(lo),
                 "close": float(c), "upVolume": 600.0, "downVolume": 400.0}
                for t, o, h, lo, c in self.owner.chart_bars
            ]  # fmt: skip
            self.push(
                {"e": "chart", "d": {"charts": [{"id": 31, "td": 20261001, "bars": bars[-1:]}]}}
            )
            self.push({"e": "chart", "d": {"charts": [{"id": 32, "td": 20261001, "bars": bars}]}})
            self.push({"e": "chart", "d": {"charts": [{"id": 32, "eoh": True}]}})
        elif endpoint == "md/subscribeQuote":
            self.push({"s": 200, "i": i})
            bid, ask = self.owner.quote
            self.push(
                {"e": "md", "d": {"quotes": [{"timestamp": stamp(NOW), "contractId": CONTRACT_ID, "entries": {
                    "Bid": {"price": float(bid), "size": 7}, "Offer": {"price": float(ask), "size": 12},
                    "Trade": {"price": float(ask), "size": 2}, "TotalTradeVolume": {"size": 4118}}}]}}
            )  # fmt: skip
        elif endpoint == "md/cancelChart":
            pass
        else:
            self.push({"s": 404, "i": i, "d": f"unknown endpoint {endpoint}"})

    async def recv(self) -> str:
        if self.closed and self.inbox.empty():
            raise ConnectionError("closed")
        return await self.inbox.get()

    async def close(self) -> None:
        self.closed = True


def attach_market_data(fake: FakeTradovate) -> Any:
    """Give ``fake`` a market-data socket factory (``md_connect=``) and recorded daily bars."""
    fake.md_token = fake.token
    fake.chart_requests = []
    fake.sockets = []
    fake.chart_bars = [
        (
            NOW.replace(hour=0) - timedelta(days=d),
            D(5400 + d),
            D(5410 + d),
            D(5390 + d),
            D(5405 + d),
        )
        for d in range(20, 0, -1)
    ]

    async def connect(url: str) -> FakeMarketDataSocket:
        fake.md_urls.append(url)
        sock = FakeMarketDataSocket(fake)
        fake.sockets.append(sock)
        return sock

    fake.md_urls = []
    return connect
