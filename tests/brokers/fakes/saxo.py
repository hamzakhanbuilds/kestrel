"""A stateful fake of the Saxo OpenAPI endpoints used by the adapter.

Documented behaviour: ExternalReference (<= 50 chars, not unique), ErrorInfo errors, TradeNotCompleted, x-request-id idempotency,
409 on identical orders without a request id.  Response fields the docs did not show are this fake's assumptions (UNVERIFIED).
"""

from __future__ import annotations

import itertools
import json
from decimal import Decimal as D
from typing import Any

import httpx

TOKEN = "saxo-token"
UIC, ASSET = 211, "Stock"
TICK = D("0.01")
WHEN = "2026-10-01T14:00:00Z"


def jr(body: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=body)


def err(code: str, message: str, status: int = 400) -> httpx.Response:
    return jr({"ErrorInfo": {"ErrorCode": code, "Message": message}}, status)


class FakeSaxo:
    def __init__(self) -> None:
        self.quote = (D("189.99"), D("190.00"))
        self.working: dict[str, dict[str, Any]] = {}
        self.activities: list[dict[str, Any]] = []
        self.position = {"qty": D(0), "avg": D(0)}
        self.calls: list[tuple[str, str]] = []
        self.bodies: list[dict[str, Any]] = []
        self.request_ids: dict[str, httpx.Response] = {}
        self.seen_bodies: set[str] = set()
        self.fail_next: list[httpx.Response | Exception] = []
        self.fail_only: str | None = None
        self.accept_then_drop = False
        self._ids = itertools.count(1)
        self._logs = itertools.count(1)
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:  # noqa: PLR0911, PLR0912
        method, path = request.method, request.url.path
        route = path.removeprefix("/sim/openapi")
        self.calls.append((method, route))
        if self.fail_next and (
            self.fail_only is None or f"{method} {route}".startswith(self.fail_only)
        ):
            scripted = self.fail_next.pop(0)
            if isinstance(scripted, Exception):
                raise scripted
            return scripted
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            return err("InvalidToken", "token invalid", 401)
        body = json.loads(request.content) if request.content else {}
        q = dict(request.url.params)
        if body:
            self.bodies.append(body)
        if route == "/port/v1/clients/me":
            return jr({"ClientKey": "CK1", "Name": "Test"})
        if route == "/port/v1/accounts/me":
            return jr(
                {
                    "Data": [
                        {"AccountKey": "AK0", "AccountId": "OLD", "Active": False},
                        {"AccountKey": "AK1", "AccountId": "ACC1", "Active": True},
                    ]
                }
            )
        if route == "/port/v1/balances":
            return jr(
                {
                    "Currency": "USD",
                    "TotalValue": 100000.5,
                    "CashBalance": 80000.25,
                    "MarginUsedByCurrentPositions": 5000.0,
                    "MarginAvailableForTrading": 75000.0,
                }
            )
        if route == "/port/v1/netpositions/me":
            rows = []
            if self.position["qty"] != 0:
                rows = [
                    {
                        "NetPositionBase": {
                            "Amount": float(self.position["qty"]),
                            "AssetType": ASSET,
                            "Uic": UIC,
                            "AccountId": "ACC1",
                        },
                        "NetPositionView": {
                            "AverageOpenPrice": float(self.position["avg"]),
                            "CurrentPrice": float(self.quote[1]),
                        },
                    }
                ]
            return jr({"Data": rows})
        if route == "/port/v1/orders/me":
            return jr({"Data": [self._open(o) for o in self.working.values()]})
        if route == "/cs/v1/audit/orderactivities":
            return jr({"Data": self.activities})
        if route == "/trade/v2/orders" and method == "POST":
            return self._place(request, body)
        if route == "/trade/v2/orders" and method == "PATCH":
            return self._modify(body)
        if route.startswith("/trade/v2/orders/") and method == "DELETE":
            return self._cancel(route.rsplit("/", 1)[1])
        if route == "/trade/v1/infoprices/list":
            if str(UIC) not in q["Uics"].split(","):
                return jr({"Data": []})
            bid, ask = self.quote
            return jr(
                {
                    "Data": [
                        {
                            "Uic": UIC,
                            "AssetType": ASSET,
                            "LastUpdated": WHEN,
                            "Quote": {
                                "Bid": float(bid),
                                "Ask": float(ask),
                                "Mid": float((bid + ask) / 2),
                            },
                        }
                    ]
                }
            )
        if route == "/chart/v1/charts":
            if int(q["Horizon"]) not in (1, 5, 15, 30, 60, 240, 1440):
                return err("InvalidHorizon", "bad horizon")
            return jr(
                {
                    "Data": [
                        {
                            "Time": f"2026-09-{20 + i:02d}T00:00:00Z",
                            "Open": 189 + i,
                            "High": 191 + i,
                            "Low": 188 + i,
                            "Close": 190 + i,
                            "Volume": 1000 + i,
                        }
                        for i in range(1, 5)
                    ]
                }
            )
        return httpx.Response(404, json={"Message": f"no route {method} {route}"})

    @staticmethod
    def _open(o: dict[str, Any]) -> dict[str, Any]:
        return {
            k: (float(v) if isinstance(v, D) else v) for k, v in o.items() if not k.startswith("_")
        }

    def _activity(self, o: dict[str, Any], status: str, **extra: Any) -> None:
        self.activities.append(
            {
                "LogId": str(next(self._logs)),
                "OrderId": o["OrderId"],
                "ExternalReference": o["ExternalReference"],
                "Status": status,
                "ActivityTime": WHEN,
                "Uic": UIC,
                "AssetType": ASSET,
                "BuySell": o["BuySell"],
                "Amount": o["Amount"],
                "OrderType": o["OpenOrderType"],
                "Price": float(o["Price"]) if o.get("Price") is not None else None,
                **extra,
            }
        )

    def _place(self, request: httpx.Request, b: dict[str, Any]) -> httpx.Response:
        rid, text = request.headers.get("x-request-id"), request.content.decode()
        if rid in self.request_ids:
            return self.request_ids[rid]  # same request id: replay, never a second order
        if text in self.seen_bodies and rid is None:
            return err("DuplicateOrder", "identical order within 15 seconds", 409)
        self.seen_bodies.add(text)
        if b["AccountKey"] != "AK1" or b.get("ManualOrder") is not False:
            return err("InvalidRequest", "AccountKey/ManualOrder")
        if len(b.get("ExternalReference", "")) > 50:
            return err("InvalidRequest", "ExternalReference too long")
        if b["Uic"] != UIC:
            return err("InvalidUic", "unknown instrument")
        price = D(str(b["OrderPrice"])) if "OrderPrice" in b else None
        if price is not None and price % TICK != 0:
            return err("PriceNotInTickSizeIncrements", "not on a tick")
        oid = str(next(self._ids) + 5000)
        order = {
            "OrderId": oid,
            "ExternalReference": b["ExternalReference"],
            "Status": "Working",
            "Amount": b["Amount"],
            "FilledAmount": 0,
            "Price": price,
            "StopLimitPrice": b.get("StopLimitPrice"),
            "OpenOrderType": b["OrderType"],
            "BuySell": b["BuySell"],
            "Uic": UIC,
            "AssetType": ASSET,
            "AccountKey": "AK1",
            "Duration": b["OrderDuration"],
            "_bag": b,
        }
        self.working[oid] = order
        self._activity(order, "Working")
        self._match(order)
        if self.accept_then_drop:
            self.accept_then_drop = False
            raise httpx.ReadTimeout("response lost")
        res = jr({"OrderId": oid})
        if rid:
            self.request_ids[rid] = res
        return res

    def _match(self, o: dict[str, Any]) -> None:
        bid, ask = self.quote
        buy = o["BuySell"] == "Buy"
        marketable = o["OpenOrderType"] == "Market" or (
            o["OpenOrderType"] == "Limit" and (o["Price"] >= ask if buy else o["Price"] <= bid)
        )
        if marketable and o["OrderId"] in self.working:
            self.fill(o["OrderId"], D(str(o["Amount"])), ask if buy else bid)

    def fill(self, oid: str, qty: D, px: D) -> None:
        o = self.working[oid]
        buy = o["BuySell"] == "Buy"
        o["FilledAmount"] = float(D(str(o["FilledAmount"])) + qty)
        done = D(str(o["FilledAmount"])) >= D(str(o["Amount"]))
        self._activity(
            o, "FinalFill" if done else "Fill", FillAmount=float(qty), ExecutionPrice=float(px)
        )
        self.position["qty"] += qty if buy else -qty
        self.position["avg"] = px
        if done:
            del self.working[oid]

    def _modify(self, b: dict[str, Any]) -> httpx.Response:
        o = self.working.get(str(b["OrderId"]))
        if o is None:
            return err("OrderNotFound", "order not working", 404)
        if "OrderPrice" in b:
            o["Price"] = D(str(b["OrderPrice"]))
        o["Amount"] = b["Amount"]
        self._match(o)
        return jr({"OrderId": b["OrderId"]})

    def _cancel(self, oid: str) -> httpx.Response:
        o = self.working.pop(oid, None)
        if o is None:
            return err("OrderNotFound", "order not working", 404)
        self._activity(o, "Cancelled")
        return jr({"Orders": [{"OrderId": oid}]})
