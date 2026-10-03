"""A stateful fake of the Fyers v3 REST API and its symbol-master CSV files (shapes UNVERIFIED, see docs/brokers/fyers.md)."""

from __future__ import annotations

import csv
import io
import itertools
import json
from datetime import UTC, datetime
from decimal import Decimal as D
from typing import Any

import httpx

APP_ID, TOKEN = "ABCD1234-100", "fyers-test-token"
RELIANCE, TCS, FUT = "NSE:RELIANCE-EQ", "NSE:TCS-EQ", "NSE:NIFTY26OCTFUT"
EXPIRY = int(datetime(2026, 10, 27, 10, 0, tzinfo=UTC).timestamp())


def _row(
    ticker: str,
    name: str,
    lot: str,
    tick: str,
    expiry: str = "",
    underlying: str = "",
    strike: str = "-1.0",
    opt: str = "XX",
) -> list[str]:
    cols = [""] * 18
    cols[1], cols[3], cols[4], cols[8], cols[9] = name, lot, tick, expiry, ticker
    cols[13], cols[15], cols[16] = underlying, strike, opt
    return cols


CM = [
    _row(RELIANCE, "RELIANCE INDUSTRIES", "1", "0.05"),
    _row(TCS, "TCS", "1", "0.05"),
    _row("NSE:RELIANCE-BE", "RELIANCE INDUSTRIES", "1", "0.05"),
    _row("NSE:BADLOT-EQ", "BADLOT", "0", "0.05"),
    _row("NSE:NIFTY50-INDEX", "Nifty 50", "1", "0.0"),
]
FO = [
    _row(FUT, "NIFTY OCT FUT", "75", "0.05", str(EXPIRY), "NIFTY"),
    _row(
        "NSE:NIFTY26OCT25000CE",
        "NIFTY 25000 CE",
        "75",
        "0.05",
        str(EXPIRY),
        "NIFTY",
        "25000.0",
        "CE",
    ),
]


def to_csv(rows: list[list[str]]) -> str:
    out = io.StringIO()
    csv.writer(out).writerows(rows)
    return out.getvalue()


def ok(**kw: Any) -> httpx.Response:
    return httpx.Response(200, json={"s": "ok", "code": 200, "message": "", **kw})


def err(message: str, code: int = -50, status: int = 400) -> httpx.Response:
    return httpx.Response(status, json={"s": "error", "code": code, "message": message})


class FakeFyers:
    def __init__(self) -> None:
        self.quotes = {RELIANCE: (D("2499.90"), D("2500.00")), TCS: (D("3999.90"), D("4000.00"))}
        self.orders: dict[str, dict[str, Any]] = {}
        self.trades: list[dict[str, Any]] = []
        self.positions: dict[str, dict[str, D]] = {}
        self.calls: list[tuple[str, str]] = []
        self.fail_next: list[httpx.Response | Exception] = []
        self.fail_only: str | None = None
        self.accept_then_drop = False
        self.master_status = 200
        self._ids = itertools.count(1)
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:  # noqa: PLR0911, PLR0912
        method, path = request.method, request.url.path
        self.calls.append((method, path))
        if request.url.host == "public.fyers.in":
            if self.master_status != 200:
                return httpx.Response(self.master_status)
            if path.endswith("NSE_CM.csv"):
                return httpx.Response(200, text=to_csv(CM))
            if path.endswith("NSE_FO.csv"):
                return httpx.Response(200, text=to_csv(FO))
            return httpx.Response(200, text="")  # BSE_CM: empty
        if self.fail_next and (
            self.fail_only is None or f"{method} {path}".startswith(self.fail_only)
        ):
            scripted = self.fail_next.pop(0)
            if isinstance(scripted, Exception):
                raise scripted
            return scripted
        if request.headers.get("Authorization") != f"{APP_ID}:{TOKEN}":
            return err("Could not authenticate the user: invalid token", -16, 401)
        q = dict(request.url.params)
        body = json.loads(request.content) if request.content else {}
        if path == "/api/v3/profile":
            return ok(data={"fy_id": "XA00001"})
        if path == "/api/v3/funds":
            return ok(
                fund_limit=[
                    {"id": 1, "title": "Total Balance", "equityAmount": 100000.75},
                    {"id": 2, "title": "Utilized Amount", "equityAmount": 10000.25},
                    {"id": 10, "title": "Available Balance", "equityAmount": 90000.5},
                ]
            )
        if path == "/api/v3/positions":
            return ok(
                netPositions=[
                    {
                        "symbol": s,
                        "netQty": int(p["qty"]),
                        "netAvg": float(p["avg"]),
                        "ltp": float(p["avg"]),
                        "productType": "CNC",
                    }
                    for s, p in self.positions.items()
                    if p["qty"] != 0
                ]
            )
        if path == "/api/v3/orders" and method == "GET":
            return ok(orderBook=[self._row(o) for o in self.orders.values()])
        if path == "/api/v3/tradebook":
            return ok(tradeBook=self.trades)
        if path == "/api/v3/orders/sync":
            if method == "POST":
                return self._place(body)
            if method == "PATCH":
                return self._modify(body)
            if method == "DELETE":
                return self._cancel(body["id"])
        if path == "/data/quotes":
            rows = []
            for s in q["symbols"].split(","):
                if s in self.quotes:
                    bid, ask = self.quotes[s]
                    rows.append(
                        {
                            "n": s,
                            "s": "ok",
                            "v": {
                                "lp": float(ask),
                                "bid": float(bid),
                                "ask": float(ask),
                                "tt": "2026-10-01 20:30:00",
                            },
                        }
                    )
            return ok(d=rows)
        if path == "/data/history":
            if q["resolution"] not in ("1", "5", "15", "30", "60", "D"):
                return err("bad resolution")
            return ok(
                candles=[
                    [1790000000 + i * 86400, 2490 + i, 2510 + i, 2480 + i, 2500 + i, 1000 + i]
                    for i in range(4)
                ]
            )
        return err(f"no route {method} {path}", -1, 404)

    @staticmethod
    def _row(o: dict[str, Any]) -> dict[str, Any]:
        return {
            k: float(v) if isinstance(v, D) else v for k, v in o.items() if not k.startswith("_")
        }

    def _place(self, b: dict[str, Any]) -> httpx.Response:
        if b["symbol"] not in self.quotes:
            return err("Invalid symbol", -50)
        if b["type"] == 2 and b["limitPrice"] != 0:
            return err("limitPrice must be 0 for market orders", -50)
        oid = f"2610{next(self._ids):08d}"
        order = {
            "id": oid,
            "symbol": b["symbol"],
            "qty": b["qty"],
            "filledQty": 0,
            "tradedPrice": D(0),
            "limitPrice": D(str(b["limitPrice"])),
            "stopPrice": D(str(b["stopPrice"])),
            "side": b["side"],
            "type": b["type"],
            "productType": b["productType"],
            "status": 6,
            "orderValidity": b["validity"],
            "orderTag": f"1:{b['orderTag']}",
            "message": "",
            "orderDateTime": "2026-10-01 20:30:00",
            "_bag": b,
        }
        self.orders[oid] = order
        self._match(order)
        if self.accept_then_drop:
            self.accept_then_drop = False
            raise httpx.ReadTimeout("response lost")
        return ok(id=oid, message="Order submitted successfully")

    def _match(self, o: dict[str, Any]) -> None:
        bid, ask = self.quotes[o["symbol"]]
        buy = o["side"] == 1
        marketable = o["type"] == 2 or (
            o["type"] == 1 and (o["limitPrice"] >= ask if buy else o["limitPrice"] <= bid)
        )
        if marketable and o["status"] == 6:
            px = ask if buy else bid
            o.update(filledQty=o["qty"], tradedPrice=px, status=2)
            pos = self.positions.setdefault(o["symbol"], {"qty": D(0), "avg": px})
            pos["qty"] += o["qty"] if buy else -o["qty"]
            pos["avg"] = px
            self.trades.append(
                {
                    "tradeNumber": f"T{o['id']}",
                    "orderNumber": o["id"],
                    "symbol": o["symbol"],
                    "side": o["side"],
                    "tradedQty": o["qty"],
                    "tradePrice": float(px),
                    "orderDateTime": "2026-10-01 20:30:01",
                    "orderTag": o["orderTag"],
                    "productType": o["productType"],
                }
            )

    def _modify(self, b: dict[str, Any]) -> httpx.Response:
        o = self.orders.get(b["id"])
        if o is None or o["status"] != 6:
            return err("Order not found", -52)
        if "limitPrice" in b:
            o["limitPrice"] = D(str(b["limitPrice"]))
        if "stopPrice" in b:
            o["stopPrice"] = D(str(b["stopPrice"]))
        if "qty" in b:
            o["qty"] = b["qty"]
        self._match(o)
        return ok(id=o["id"])

    def _cancel(self, oid: str) -> httpx.Response:
        o = self.orders.get(oid)
        if o is None or o["status"] != 6:
            return err("Order not found", -52)
        o["status"] = 1
        return ok(id=oid)
