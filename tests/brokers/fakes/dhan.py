"""A stateful fake of the DhanHQ v2 REST API and its instrument CSV (documented parts; others UNVERIFIED)."""

from __future__ import annotations

import csv
import io
import itertools
import json
from decimal import Decimal as D
from typing import Any

import httpx

CLIENT_ID = "1000000001"
RELIANCE_ID, TCS_ID, FUT_ID = "2885", "11536", "35003"

COLS = [
    "SEM_EXM_EXCH_ID",
    "SEM_SEGMENT",
    "SEM_SMST_SECURITY_ID",
    "SEM_INSTRUMENT_NAME",
    "SEM_EXPIRY_CODE",
    "SEM_TRADING_SYMBOL",
    "SEM_LOT_UNITS",
    "SEM_CUSTOM_SYMBOL",
    "SEM_EXPIRY_DATE",
    "SEM_STRIKE_PRICE",
    "SEM_OPTION_TYPE",
    "SEM_TICK_SIZE",
]


def _row(
    exch: str,
    seg: str,
    sid: str,
    name: str,
    symbol: str,
    lot: str,
    expiry: str = "",
    strike: str = "-0.01",
    opt: str = "XX",
) -> list[str]:
    return [exch, seg, sid, name, "0", symbol, lot, symbol, expiry, strike, opt, "5.0000"]


ROWS = [
    _row("NSE", "E", RELIANCE_ID, "EQUITY", "RELIANCE", "1"),
    _row("NSE", "E", TCS_ID, "EQUITY", "TCS", "1"),
    _row("NSE", "E", "98", "EQUITY", "BADLOT", "0"),
    _row("NSE", "I", "13", "INDEX", "NIFTY", "1"),
    _row("NSE", "D", FUT_ID, "FUTIDX", "NIFTY-Oct2026-FUT", "75", "2026-10-27 14:30:00"),
    _row(
        "NSE",
        "D",
        "35004",
        "OPTIDX",
        "NIFTY-Oct2026-25000-CE",
        "75",
        "2026-10-27 14:30:00",
        "25000.0",
        "CE",
    ),
]


def master_csv() -> str:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(COLS)
    w.writerows(ROWS)
    return out.getvalue()


def jr(status: int, body: Any) -> httpx.Response:
    return httpx.Response(status, json=body)


def derr(code: str, message: str, status: int = 400) -> httpx.Response:
    return jr(status, {"errorType": "Order_Error", "errorCode": code, "errorMessage": message})


class FakeDhan:
    def __init__(self, token: str) -> None:
        self.token = token
        self.quotes = {
            RELIANCE_ID: (D("2499.90"), D("2500.00")),
            TCS_ID: (D("3999.90"), D("4000.00")),
        }
        self.symbols = {RELIANCE_ID: "RELIANCE", TCS_ID: "TCS"}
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
        if request.url.host == "images.dhan.co":
            return httpx.Response(
                self.master_status, text=master_csv() if self.master_status == 200 else ""
            )
        if self.fail_next and (
            self.fail_only is None or f"{method} {path}".startswith(self.fail_only)
        ):
            scripted = self.fail_next.pop(0)
            if isinstance(scripted, Exception):
                raise scripted
            return scripted
        if (
            request.headers.get("access-token") != self.token
            or request.headers.get("client-id") != CLIENT_ID
        ):
            return derr(
                "DH-901", "Client ID or user generated access token is invalid or expired.", 401
            )
        body = json.loads(request.content) if request.content else {}
        p = path.removeprefix("/v2")
        if p == "/fundlimit":
            return jr(
                200,
                {
                    "dhanClientId": CLIENT_ID,
                    "availabelBalance": 90000.5,
                    "sodLimit": 100000.75,
                    "utilizedAmount": 10000.25,
                },
            )
        if p == "/positions":
            return jr(
                200,
                [
                    {
                        "securityId": sid,
                        "exchangeSegment": "NSE_EQ",
                        "tradingSymbol": self.symbols[sid],
                        "netQty": int(pos["qty"]),
                        "costPrice": float(pos["avg"]),
                        "buyAvg": float(pos["avg"]),
                        "productType": "CNC",
                    }
                    for sid, pos in self.positions.items()
                    if pos["qty"] != 0
                ],
            )
        if p == "/orders" and method == "GET":
            return jr(200, [self._row(o) for o in self.orders.values()])
        if p == "/orders" and method == "POST":
            return self._place(body)
        if p.startswith("/orders/external/"):
            cid = p.rsplit("/", 1)[1]
            found = next((o for o in self.orders.values() if o["correlationId"] == cid), None)
            return jr(200, self._row(found)) if found else derr("DH-905", "order not found")
        if p.startswith("/orders/"):
            oid = p.rsplit("/", 1)[1]
            if method == "GET":
                return (
                    jr(200, self._row(self.orders[oid]))
                    if oid in self.orders
                    else derr("DH-905", "order not found")
                )
            if method == "PUT":
                return self._modify(oid, body)
            if method == "DELETE":
                return self._cancel(oid)
        if p == "/trades":
            return jr(200, self.trades)
        if p == "/marketfeed/quote":
            data: dict[str, Any] = {}
            for seg, ids in body.items():
                for sid in ids:
                    if str(sid) in self.quotes:
                        bid, ask = self.quotes[str(sid)]
                        data.setdefault(seg, {})[str(sid)] = {
                            "last_price": float(ask),
                            "depth": {
                                "buy": [{"quantity": 100, "orders": 3, "price": float(bid)}],
                                "sell": [{"quantity": 200, "orders": 4, "price": float(ask)}],
                            },
                        }
            return jr(200, {"data": data, "status": "success"})
        if p in ("/charts/historical", "/charts/intraday"):
            if p == "/charts/intraday" and body["interval"] not in ("1", "5", "15", "25", "60"):
                return derr("DH-905", "bad interval")
            n = 4
            return jr(
                200,
                {
                    "open": [2490.0 + i for i in range(n)],
                    "high": [2510.0 + i for i in range(n)],
                    "low": [2480.0 + i for i in range(n)],
                    "close": [2500.0 + i for i in range(n)],
                    "volume": [1000 + i for i in range(n)],
                    "timestamp": [1790000000 + i * 86400 for i in range(n)],
                },
            )
        return derr("DH-910", f"no route {method} {path}", 404)

    @staticmethod
    def _row(o: dict[str, Any]) -> dict[str, Any]:
        return {
            k: float(v) if isinstance(v, D) else v for k, v in o.items() if not k.startswith("_")
        }

    def _place(self, b: dict[str, Any]) -> httpx.Response:
        if len(b.get("correlationId", "")) > 30:
            return derr("DH-905", "correlationId too long")
        if b["securityId"] not in self.quotes:
            return derr("DH-906", "Invalid security id")
        oid = f"1126{next(self._ids):08d}"
        order = {
            "orderId": oid,
            "correlationId": b["correlationId"],
            "orderStatus": "PENDING",
            "transactionType": b["transactionType"],
            "exchangeSegment": b["exchangeSegment"],
            "productType": b["productType"],
            "orderType": b["orderType"],
            "validity": b["validity"],
            "tradingSymbol": self.symbols[b["securityId"]],
            "securityId": b["securityId"],
            "quantity": b["quantity"],
            "price": D(str(b["price"])),
            "triggerPrice": D(str(b["triggerPrice"])),
            "filledQty": 0,
            "averageTradedPrice": D(0),
            "updateTime": "2026-10-01 20:30:00",
            "_bag": b,
        }
        self.orders[oid] = order
        self._match(order)
        if self.accept_then_drop:
            self.accept_then_drop = False
            raise httpx.ReadTimeout("response lost")
        return jr(200, {"orderId": oid, "orderStatus": "TRANSIT"})

    def _match(self, o: dict[str, Any]) -> None:
        bid, ask = self.quotes[o["securityId"]]
        buy = o["transactionType"] == "BUY"
        marketable = o["orderType"] == "MARKET" or (
            o["orderType"] == "LIMIT" and (o["price"] >= ask if buy else o["price"] <= bid)
        )
        if marketable and o["orderStatus"] == "PENDING":
            px = ask if buy else bid
            o.update(filledQty=o["quantity"], averageTradedPrice=px, orderStatus="TRADED")
            pos = self.positions.setdefault(o["securityId"], {"qty": D(0), "avg": px})
            pos["qty"] += o["quantity"] if buy else -o["quantity"]
            pos["avg"] = px
            self.trades.append(
                {
                    "orderId": o["orderId"],
                    "exchangeTradeId": f"X{o['orderId']}",
                    "transactionType": o["transactionType"],
                    "exchangeSegment": o["exchangeSegment"],
                    "securityId": o["securityId"],
                    "tradedQuantity": o["quantity"],
                    "tradedPrice": float(px),
                    "exchangeTime": "2026-10-01 20:30:01",
                }
            )

    def _modify(self, oid: str, b: dict[str, Any]) -> httpx.Response:
        o = self.orders.get(oid)
        if o is None or o["orderStatus"] != "PENDING":
            return derr("DH-906", "order cannot be modified")
        o["price"], o["triggerPrice"], o["quantity"] = (
            D(str(b["price"])),
            D(str(b["triggerPrice"])),
            b["quantity"],
        )
        self._match(o)
        return jr(200, {"orderId": oid, "orderStatus": "PENDING"})

    def _cancel(self, oid: str) -> httpx.Response:
        o = self.orders.get(oid)
        if o is None or o["orderStatus"] != "PENDING":
            return derr("DH-906", "order cannot be cancelled")
        o["orderStatus"] = "CANCELLED"
        return jr(200, {"orderId": oid, "orderStatus": "CANCELLED"})
