"""A stateful fake of the Angel One SmartAPI REST endpoints and the scrip-master file.

Mirrors the behaviours the adapter must cope with: HTTP 200 with ``status: false`` for business errors,
``AG8001`` for a bad session, and an order book keyed by ``ordertag``.
"""

from __future__ import annotations

import base64
import itertools
import json
from datetime import datetime
from decimal import Decimal as D
from typing import Any

import httpx

PRIVATE_KEY = "angel-api-key"
RELIANCE_TOKEN, TCS_TOKEN, FUT_TOKEN = "2885", "11536", "35003"
IP = ("192.168.1.10", "203.0.113.7", "aa:bb:cc:dd:ee:ff")


def make_jwt(expires: datetime) -> str:
    def enc(obj: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{enc({'alg': 'HS256'})}.{enc({'exp': int(expires.timestamp()), 'sub': 'A1234'})}.sig"


MASTER = [
    {
        "token": RELIANCE_TOKEN,
        "symbol": "RELIANCE-EQ",
        "name": "RELIANCE",
        "expiry": "",
        "strike": "-1.000000",
        "lotsize": "1",
        "instrumenttype": "",
        "exch_seg": "NSE",
        "tick_size": "5.000000",
    },
    {
        "token": TCS_TOKEN,
        "symbol": "TCS-EQ",
        "name": "TCS",
        "expiry": "",
        "strike": "-1.000000",
        "lotsize": "1",
        "instrumenttype": "",
        "exch_seg": "NSE",
        "tick_size": "5.000000",
    },
    {
        "token": "99",
        "symbol": "RELIANCE-BE",
        "name": "RELIANCE",
        "expiry": "",
        "strike": "-1.000000",
        "lotsize": "1",
        "instrumenttype": "",
        "exch_seg": "NSE",
        "tick_size": "5.000000",
    },  # other series: skipped
    {
        "token": "98",
        "symbol": "BADLOT-EQ",
        "name": "BADLOT",
        "expiry": "",
        "strike": "-1.000000",
        "lotsize": "0",
        "instrumenttype": "",
        "exch_seg": "NSE",
        "tick_size": "5.000000",
    },
    {
        "token": FUT_TOKEN,
        "symbol": "NIFTY27OCT26FUT",
        "name": "NIFTY",
        "expiry": "27OCT2026",
        "strike": "-1.000000",
        "lotsize": "75",
        "instrumenttype": "FUTIDX",
        "exch_seg": "NFO",
        "tick_size": "5.000000",
    },
    {
        "token": "35004",
        "symbol": "NIFTY27OCT2625000CE",
        "name": "NIFTY",
        "expiry": "27OCT2026",
        "strike": "2500000.000000",
        "lotsize": "75",
        "instrumenttype": "OPTIDX",
        "exch_seg": "NFO",
        "tick_size": "5.000000",
    },
    {
        "token": "26000",
        "symbol": "Nifty 50",
        "name": "NIFTY",
        "expiry": "",
        "strike": "-1.000000",
        "lotsize": "1",
        "instrumenttype": "AMXIDX",
        "exch_seg": "NSE",
        "tick_size": "0.000000",
    },
    {
        "token": "5",
        "symbol": "GOLDM",
        "name": "GOLDM",
        "expiry": "",
        "strike": "-1.000000",
        "lotsize": "1",
        "instrumenttype": "FUTCOM",
        "exch_seg": "MCX",
        "tick_size": "100.000000",
    },
]


def ok(data: Any) -> httpx.Response:
    return httpx.Response(
        200, json={"status": True, "message": "SUCCESS", "errorcode": "", "data": data}
    )


def fail(message: str, code: str = "") -> httpx.Response:
    return httpx.Response(
        200, json={"status": False, "message": message, "errorcode": code, "data": None}
    )


class FakeAngelOne:
    def __init__(self, token: str) -> None:
        self.token = token
        self.quotes = {
            RELIANCE_TOKEN: (D("2499.90"), D("2500.00")),
            TCS_TOKEN: (D("3999.90"), D("4000.00")),
        }
        self.symbols = {RELIANCE_TOKEN: "RELIANCE-EQ", TCS_TOKEN: "TCS-EQ"}
        self.orders: dict[str, dict[str, Any]] = {}
        self.trades: list[dict[str, Any]] = []
        self.positions: dict[str, dict[str, D]] = {}
        self.calls: list[tuple[str, str]] = []
        self.sent_headers: list[dict[str, str]] = []
        self.fail_next: list[httpx.Response | Exception] = []
        self.fail_only: str | None = None
        self.accept_then_drop = False
        self.master_status = 200
        self._ids = itertools.count(2610000000001)
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:  # noqa: PLR0911, PLR0912
        method, path = request.method, request.url.path
        self.calls.append((method, path))
        if request.url.host == "margincalculator.angelbroking.com":
            if self.master_status != 200:
                return httpx.Response(self.master_status)
            return httpx.Response(200, content=json.dumps(MASTER).encode())
        if self.fail_next and (
            self.fail_only is None or f"{method} {path}".startswith(self.fail_only)
        ):
            scripted = self.fail_next.pop(0)
            if isinstance(scripted, Exception):
                raise scripted
            return scripted
        self.sent_headers.append(dict(request.headers))
        if (
            request.headers.get("Authorization") != f"Bearer {self.token}"
            or request.headers.get("X-PrivateKey") != PRIVATE_KEY
        ):
            return fail("Invalid Token", "AG8001")
        body = json.loads(request.content) if request.content else {}
        p = path.removeprefix("/rest/secure/angelbroking")
        if p == "/user/v1/getProfile":
            return ok({"clientcode": "A1234", "name": "TEST USER"})
        if p == "/user/v1/getRMS":
            return ok(
                {"net": "100000.75", "availablecash": "90000.50", "utilisedamount": "10000.25"}
            )
        if p == "/order/v1/getPosition":
            return ok(
                [
                    {
                        "exchange": "NSE",
                        "symboltoken": t,
                        "tradingsymbol": self.symbols[t],
                        "netqty": str(int(pos["qty"])),
                        "avgnetprice": str(pos["avg"]),
                        "ltp": str(pos["avg"]),
                        "producttype": "DELIVERY",
                    }
                    for t, pos in self.positions.items()
                    if pos["qty"] != 0
                ]
            )
        if p == "/order/v1/getOrderBook":
            return ok([self._row(o) for o in self.orders.values()])
        if p == "/order/v1/placeOrder":
            return self._place(body)
        if p == "/order/v1/modifyOrder":
            return self._modify(body)
        if p == "/order/v1/cancelOrder":
            return self._cancel(body["orderid"])
        if p == "/order/v1/getTradeBook":
            return ok(self.trades)
        if p == "/market/v1/quote/":
            fetched = []
            for tok in body["exchangeTokens"].get("NSE", []):
                if tok in self.quotes:
                    bid, ask = self.quotes[tok]
                    fetched.append(
                        {
                            "exchange": "NSE",
                            "symbolToken": tok,
                            "ltp": float(ask),
                            "exchFeedTime": "01-Oct-2026 20:30:00",
                            "depth": {
                                "buy": [{"price": float(bid), "quantity": 100}],
                                "sell": [{"price": float(ask), "quantity": 200}],
                            },
                        }
                    )
            return ok({"fetched": fetched, "unfetched": []})
        if p == "/historical/v1/getCandleData":
            if body["interval"] not in (
                "ONE_DAY",
                "FIVE_MINUTE",
                "ONE_MINUTE",
                "FIFTEEN_MINUTE",
                "THIRTY_MINUTE",
                "ONE_HOUR",
            ):
                return fail("Invalid interval", "AB1004")
            return ok(
                [
                    [
                        f"2026-09-{20 + i:02d}T09:15:00+05:30",
                        2490 + i,
                        2510 + i,
                        2480 + i,
                        2500 + i,
                        1000 + i,
                    ]
                    for i in range(1, 5)
                ]
            )
        return httpx.Response(404, json={"message": f"no route {method} {path}"})

    @staticmethod
    def _row(o: dict[str, Any]) -> dict[str, Any]:
        return {k: str(v) if isinstance(v, D) else v for k, v in o.items() if not k.startswith("_")}

    def _place(self, b: dict[str, Any]) -> httpx.Response:
        if b["symboltoken"] not in self.quotes:
            return fail("Invalid symbol token", "AB1007")
        if b["ordertype"] == "MARKET" and D(b["price"]) != 0:
            return fail("Price must be 0 for market orders", "AB1010")
        oid = str(next(self._ids))
        order = {
            "orderid": oid,
            "uniqueorderid": f"U{oid}",
            "exchange": b["exchange"],
            "symboltoken": b["symboltoken"],
            "tradingsymbol": b["tradingsymbol"],
            "transactiontype": b["transactiontype"],
            "ordertype": b["ordertype"],
            "producttype": b["producttype"],
            "duration": b["duration"],
            "variety": b["variety"],
            "price": D(b["price"]),
            "triggerprice": D(b["triggerprice"]),
            "quantity": b["quantity"],
            "filledshares": "0",
            "averageprice": D(0),
            "orderstatus": "open",
            "text": "",
            "ordertag": b.get("ordertag"),
            "updatetime": "01-Oct-2026 20:30:00",
            "_bag": b,
        }
        self.orders[oid] = order
        self._match(order)
        if self.accept_then_drop:
            self.accept_then_drop = False
            raise httpx.ReadTimeout("response lost")
        return ok({"script": b["tradingsymbol"], "orderid": oid, "uniqueorderid": f"U{oid}"})

    def _match(self, o: dict[str, Any]) -> None:
        bid, ask = self.quotes[o["symboltoken"]]
        buy = o["transactiontype"] == "BUY"
        marketable = o["ordertype"] == "MARKET" or (
            o["ordertype"] == "LIMIT" and (o["price"] >= ask if buy else o["price"] <= bid)
        )
        if marketable and o["orderstatus"] == "open":
            px, qty = (ask if buy else bid), int(o["quantity"])
            o.update(filledshares=str(qty), averageprice=px, orderstatus="complete")
            pos = self.positions.setdefault(o["symboltoken"], {"qty": D(0), "avg": px})
            pos["qty"] += qty if buy else -qty
            pos["avg"] = px
            self.trades.append(
                {
                    "fillid": f"F{o['orderid']}",
                    "orderid": o["orderid"],
                    "exchange": o["exchange"],
                    "symboltoken": o["symboltoken"],
                    "transactiontype": o["transactiontype"],
                    "fillsize": str(qty),
                    "fillprice": str(px),
                    "filltime": "20:30:01",
                }
            )

    def _modify(self, b: dict[str, Any]) -> httpx.Response:
        o = self.orders.get(b["orderid"])
        if o is None or o["orderstatus"] != "open":
            return fail("Order not found", "AB1014")
        o["price"], o["triggerprice"], o["quantity"] = (
            D(b["price"]),
            D(b["triggerprice"]),
            b["quantity"],
        )
        self._match(o)
        return ok({"orderid": o["orderid"], "uniqueorderid": o["uniqueorderid"]})

    def _cancel(self, oid: str) -> httpx.Response:
        o = self.orders.get(oid)
        if o is None or o["orderstatus"] != "open":
            return fail("Order not found", "AB1014")
        o["orderstatus"] = "cancelled"
        return ok({"orderid": oid, "uniqueorderid": o["uniqueorderid"]})
