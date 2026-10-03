"""A stateful fake of the Schwab Trader API as the adapter understands it (shapes UNVERIFIED, see docs/brokers/schwab.md)."""

from __future__ import annotations

import itertools
import json
from decimal import Decimal as D
from typing import Any

import httpx

TOKEN, HASH, NUMBER = "schwab-token", "HASHVAL123", "12345678"
BASE = "https://api.schwabapi.com"
WHEN = "2026-10-01T14:00:00+0000"


def jr(body: Any, status: int = 200, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(status, json=body, headers=headers)


class FakeSchwab:
    def __init__(self) -> None:
        self.quote = (D("189.99"), D("190.00"))
        self.orders: dict[int, dict[str, Any]] = {}
        self.position = {"qty": D(0), "avg": D(0)}
        self.calls: list[tuple[str, str]] = []
        self.bodies: list[dict[str, Any]] = []
        self.fail_next: list[httpx.Response | Exception] = []
        self.fail_only: str | None = None
        self.accept_then_drop = False
        self._ids = itertools.count(3000001)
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
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            return jr({"message": "Unauthorized"}, 401)
        body = json.loads(request.content) if request.content else {}
        if body:
            self.bodies.append(body)
        q = dict(request.url.params)
        if path == "/trader/v1/accounts/accountNumbers":
            return jr(
                [
                    {"accountNumber": "99999999", "hashValue": "OTHER"},
                    {"accountNumber": NUMBER, "hashValue": HASH},
                ]
            )
        if path == f"/trader/v1/accounts/{HASH}":
            acct: dict[str, Any] = {
                "accountNumber": NUMBER,
                "currentBalances": {
                    "liquidationValue": 100000.5,
                    "cashBalance": 40000.25,
                    "availableFunds": 90000.0,
                },
            }
            if q.get("fields") == "positions" and self.position["qty"] != 0:
                qty = self.position["qty"]
                acct["positions"] = [
                    {
                        "longQuantity": float(max(qty, 0)),
                        "shortQuantity": float(max(-qty, 0)),
                        "averagePrice": float(self.position["avg"]),
                        "marketValue": float(abs(qty) * self.quote[1]),
                        "instrument": {"symbol": "AAPL", "assetType": "EQUITY"},
                    }
                ]
            return jr({"securitiesAccount": acct})
        if path == f"/trader/v1/accounts/{HASH}/orders" and method == "GET":
            return jr([self._row(o) for o in self.orders.values()])
        if path == f"/trader/v1/accounts/{HASH}/orders" and method == "POST":
            return self._place(body)
        if path.startswith(f"/trader/v1/accounts/{HASH}/orders/"):
            oid = int(path.rsplit("/", 1)[1])
            if method == "DELETE":
                return self._cancel(oid)
            if method == "PUT":
                return self._replace(oid, body)
        if path == "/marketdata/v1/quotes":
            bid, ask = self.quote
            return jr(
                {
                    "AAPL": {
                        "quote": {
                            "bidPrice": float(bid),
                            "askPrice": float(ask),
                            "lastPrice": float(ask),
                            "bidSize": 100,
                            "askSize": 200,
                            "quoteTime": 1790000000000,
                        }
                    }
                }
            )
        if path == "/marketdata/v1/pricehistory":
            return jr(
                {
                    "candles": [
                        {
                            "open": 189 + i,
                            "high": 191 + i,
                            "low": 188 + i,
                            "close": 190 + i,
                            "volume": 1000 + i,
                            "datetime": 1789000000000 + i * 86_400_000,
                        }
                        for i in range(4)
                    ],
                    "symbol": q["symbol"],
                }
            )
        return jr({"message": f"no route {method} {path}"}, 404)

    @staticmethod
    def _row(o: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in o.items() if not k.startswith("_")}

    def _create(self, b: dict[str, Any]) -> int:
        oid = next(self._ids)
        leg = b["orderLegCollection"][0]
        self.orders[oid] = {
            "orderId": oid,
            "status": "WORKING",
            "quantity": leg["quantity"],
            "filledQuantity": 0,
            "orderType": b["orderType"],
            "session": b["session"],
            "duration": b["duration"],
            "orderStrategyType": b["orderStrategyType"],
            "enteredTime": WHEN,
            "orderLegCollection": b["orderLegCollection"],
            "orderActivityCollection": [],
            "price": float(D(b["price"])) if "price" in b else None,
            "stopPrice": float(D(b["stopPrice"])) if "stopPrice" in b else None,
            "_bag": b,
        }
        return oid

    def _place(self, b: dict[str, Any]) -> httpx.Response:
        leg = b["orderLegCollection"][0]
        if leg["instrument"]["symbol"] != "AAPL":
            return jr({"message": "Invalid symbol"}, 400)
        oid = self._create(b)
        self._match(oid)
        if self.accept_then_drop:
            self.accept_then_drop = False
            raise httpx.ReadTimeout("response lost")
        return httpx.Response(
            201, headers={"Location": f"{BASE}/trader/v1/accounts/{HASH}/orders/{oid}"}
        )

    def _match(self, oid: int) -> None:
        o = self.orders[oid]
        bid, ask = self.quote
        buy = o["orderLegCollection"][0]["instruction"].startswith("BUY")
        price = D(str(o["price"])) if o["price"] is not None else None
        marketable = o["orderType"] == "MARKET" or (
            o["orderType"] == "LIMIT"
            and price is not None
            and (price >= ask if buy else price <= bid)
        )
        if marketable and o["status"] == "WORKING":
            self.fill(oid, D(o["quantity"]) - D(o["filledQuantity"]), ask if buy else bid)

    def fill(self, oid: int, qty: D, px: D) -> None:
        o = self.orders[oid]
        buy = o["orderLegCollection"][0]["instruction"].startswith("BUY")
        o["filledQuantity"] = int(D(o["filledQuantity"]) + qty)
        n = len(o["orderActivityCollection"])
        o["orderActivityCollection"].append(
            {
                "activityType": "EXECUTION",
                "executionType": "FILL",
                "quantity": float(qty),
                "executionLegs": [
                    {
                        "legId": 1,
                        "quantity": float(qty),
                        "price": float(px),
                        "time": f"2026-10-01T14:00:{n:02d}+0000",
                    }
                ],
            }
        )
        if o["filledQuantity"] >= o["quantity"]:
            o["status"] = "FILLED"
        self.position["qty"] += qty if buy else -qty
        self.position["avg"] = px

    def _replace(self, oid: int, b: dict[str, Any]) -> httpx.Response:
        o = self.orders.get(oid)
        if o is None or o["status"] != "WORKING":
            return jr({"message": "order not replaceable"}, 400)
        o["status"] = "REPLACED"
        new = self._create(b)
        self._match(new)
        return httpx.Response(
            201, headers={"Location": f"{BASE}/trader/v1/accounts/{HASH}/orders/{new}"}
        )

    def _cancel(self, oid: int) -> httpx.Response:
        o = self.orders.get(oid)
        if o is None or o["status"] != "WORKING":
            return jr({"message": "order not cancelable"}, 400)
        o["status"] = "CANCELED"
        return httpx.Response(200)

    def plant(self, b: dict[str, Any]) -> int:
        """An order that exists at the broker though the response was lost."""
        return self._create(b)
