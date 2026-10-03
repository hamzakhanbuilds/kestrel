"""A stateful fake of the Upstox v2 REST API and its instrument files."""

from __future__ import annotations

import gzip
import itertools
import json
from datetime import UTC, datetime
from decimal import Decimal as D
from typing import Any

import httpx

TOKEN = "upstox-test-token"
RELIANCE, TCS, NIFTY_FUT = "NSE_EQ|INE002A01018", "NSE_EQ|INE467B01029", "NSE_FO|35003"
EXPIRY_MS = int(datetime(2026, 10, 27, 10, 0, tzinfo=UTC).timestamp() * 1000)

NSE_ROWS = [
    {
        "segment": "NSE_EQ",
        "name": "RELIANCE INDUSTRIES LTD",
        "exchange": "NSE",
        "instrument_type": "EQ",
        "instrument_key": RELIANCE,
        "lot_size": 1,
        "freeze_quantity": 100000.0,
        "tick_size": 5.0,
        "trading_symbol": "RELIANCE",
    },
    {
        "segment": "NSE_EQ",
        "name": "TCS",
        "exchange": "NSE",
        "instrument_type": "EQ",
        "instrument_key": TCS,
        "lot_size": 1,
        "tick_size": 5.0,
        "trading_symbol": "TCS",
    },
    {
        "segment": "NSE_EQ",
        "name": "GOLD ETF",
        "exchange": "NSE",
        "instrument_type": "EQ",
        "instrument_key": "NSE_EQ|INF0",
        "lot_size": 0,
        "tick_size": 1.0,
        "trading_symbol": "BADLOT",
    },
    {
        "segment": "NSE_INDEX",
        "name": "Nifty 50",
        "exchange": "NSE",
        "instrument_type": "INDEX",
        "instrument_key": "NSE_INDEX|Nifty 50",
        "trading_symbol": "NIFTY",
    },
    {
        "segment": "NSE_FO",
        "name": "NIFTY",
        "exchange": "NSE",
        "instrument_type": "FUT",
        "instrument_key": NIFTY_FUT,
        "lot_size": 75,
        "freeze_quantity": 1800.0,
        "tick_size": 5.0,
        "trading_symbol": "NIFTY FUT 27 OCT 26",
        "underlying_symbol": "NIFTY",
        "expiry": EXPIRY_MS,
    },
    {
        "segment": "NSE_FO",
        "name": "NIFTY",
        "exchange": "NSE",
        "instrument_type": "CE",
        "instrument_key": "NSE_FO|35004",
        "lot_size": 75,
        "tick_size": 5.0,
        "trading_symbol": "NIFTY 25000 CE 27 OCT 26",
        "underlying_symbol": "NIFTY",
        "expiry": EXPIRY_MS,
        "strike_price": 25000.0,
    },
]


def jr(status: int, body: Any) -> httpx.Response:
    return httpx.Response(status, json=body)


class FakeUpstox:
    def __init__(self) -> None:
        self.quotes = {RELIANCE: (D("2499.90"), D("2500.00")), TCS: (D("3999.90"), D("4000.00"))}
        self.symbols = {RELIANCE: "RELIANCE", TCS: "TCS"}
        self.orders: dict[str, dict[str, Any]] = {}
        self.trades: list[dict[str, Any]] = []
        self.positions: dict[str, dict[str, D]] = {}
        self.calls: list[tuple[str, str, str]] = []  # (host, method, path)
        self.fail_next: list[httpx.Response | Exception] = []
        self.fail_only: str | None = None
        self.accept_then_drop = False
        self.assets_status = 200
        self._ids = itertools.count(2600000000001)
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:  # noqa: PLR0911, PLR0912
        host, method, path = request.url.host, request.method, request.url.path
        self.calls.append((host, method, path))
        if host == "assets.upstox.com":
            if self.assets_status != 200:
                return httpx.Response(self.assets_status)
            if path.endswith("/NSE.json.gz"):
                return httpx.Response(200, content=gzip.compress(json.dumps(NSE_ROWS).encode()))
            if path.endswith("/BSE.json.gz"):
                return httpx.Response(200, content=gzip.compress(b"[]"))
            return httpx.Response(404)
        if self.fail_next and (
            self.fail_only is None or f"{method} {path}".startswith(self.fail_only)
        ):
            scripted = self.fail_next.pop(0)
            if isinstance(scripted, Exception):
                raise scripted
            return scripted
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            return jr(
                401,
                {
                    "status": "error",
                    "errors": [
                        {"errorCode": "UDAPI100050", "message": "Invalid token used to access API"}
                    ],
                },
            )
        q = dict(request.url.params)
        body = json.loads(request.content) if request.content else {}
        if path == "/v2/user/profile":
            return jr(200, {"status": "success", "data": {"user_id": "AB1234"}})
        if path == "/v2/user/get-funds-and-margin":
            return jr(
                200,
                {
                    "status": "success",
                    "data": {
                        "equity": {
                            "available_margin": 90000.5,
                            "used_margin": 10000.25,
                            "notional_cash": 95000.0,
                        }
                    },
                },
            )
        if path == "/v2/portfolio/short-term-positions":
            rows = [
                {
                    "instrument_token": k,
                    "trading_symbol": self.symbols.get(k, "X"),
                    "quantity": int(p["qty"]),
                    "average_price": float(p["avg"]),
                    "last_price": float(p["avg"]),
                    "product": "D",
                }
                for k, p in self.positions.items()
                if p["qty"] != 0
            ]
            return jr(200, {"status": "success", "data": rows})
        if path == "/v2/order/retrieve-all":
            return jr(
                200, {"status": "success", "data": [self._row(o) for o in self.orders.values()]}
            )
        if path == "/v2/order/place":
            return self._place(host, body)
        if path == "/v2/order/modify":
            return self._modify(body)
        if path == "/v2/order/cancel":
            return self._cancel(q["order_id"])
        if path == "/v2/order/trades/get-trades-for-day":
            return jr(200, {"status": "success", "data": self.trades})
        if path == "/v2/market-quote/quotes":
            data = {}
            for key in q["instrument_key"].split(","):
                if key in self.quotes:
                    bid, ask = self.quotes[key]
                    data[f"NSE_EQ:{self.symbols[key]}"] = {
                        "instrument_token": key,
                        "last_price": float(ask),
                        "timestamp": "2026-10-01T20:30:00+05:30",
                        "depth": {
                            "buy": [{"price": float(bid), "quantity": 100}],
                            "sell": [{"price": float(ask), "quantity": 200}],
                        },
                    }
            return jr(200, {"status": "success", "data": data})
        if path.startswith("/v2/historical-candle/"):
            candles = [
                [
                    f"2026-09-{20 + i:02d}T00:00:00+05:30",
                    2490 + i,
                    2510 + i,
                    2480 + i,
                    2500 + i,
                    1000 + i,
                    0,
                ]
                for i in range(1, 5)
            ]
            return jr(200, {"status": "success", "data": {"candles": candles}})
        return jr(
            404,
            {
                "status": "error",
                "errors": [{"errorCode": "UDAPI100060", "message": f"no route {method} {path}"}],
            },
        )

    @staticmethod
    def _row(o: dict[str, Any]) -> dict[str, Any]:
        return {k: (float(v) if isinstance(v, D) else v) for k, v in o.items()}

    def _place(self, host: str, b: dict[str, Any]) -> httpx.Response:
        if host != "api-hft.upstox.com":
            return jr(
                400,
                {
                    "status": "error",
                    "errors": [
                        {"errorCode": "UDAPI100999", "message": "orders must use the hft host"}
                    ],
                },
            )
        if b["instrument_token"] not in self.quotes:
            return jr(
                400,
                {
                    "status": "error",
                    "errors": [{"errorCode": "UDAPI1021", "message": "Invalid instrument"}],
                },
            )
        if b["order_type"] == "MARKET" and b.get("market_protection") is None:
            return jr(
                400,
                {
                    "status": "error",
                    "errors": [
                        {"errorCode": "UDAPI100072", "message": "market protection required"}
                    ],
                },
            )
        oid = str(next(self._ids))
        order = {
            "order_id": oid,
            "instrument_token": b["instrument_token"],
            "trading_symbol": self.symbols[b["instrument_token"]],
            "product": b["product"],
            "order_type": b["order_type"],
            "transaction_type": b["transaction_type"],
            "validity": b["validity"],
            "price": D(str(b["price"])),
            "trigger_price": D(str(b["trigger_price"])),
            "quantity": b["quantity"],
            "filled_quantity": 0,
            "average_price": D(0),
            "status": "open",
            "status_message": None,
            "tag": b.get("tag"),
            "exchange_timestamp": "2026-10-01 20:30:00",
            "_bag": b,
        }
        self.orders[oid] = order
        self._match(order)
        if self.accept_then_drop:
            self.accept_then_drop = False
            raise httpx.ReadTimeout("response lost")
        return jr(200, {"status": "success", "data": {"order_id": oid}})

    def _match(self, o: dict[str, Any]) -> None:
        bid, ask = self.quotes[o["instrument_token"]]
        buy = o["transaction_type"] == "BUY"
        marketable = o["order_type"] == "MARKET" or (
            o["order_type"] == "LIMIT" and (o["price"] >= ask if buy else o["price"] <= bid)
        )
        if marketable and o["status"] == "open":
            px = ask if buy else bid
            o["filled_quantity"], o["average_price"], o["status"] = o["quantity"], px, "complete"
            sign = 1 if buy else -1
            pos = self.positions.setdefault(o["instrument_token"], {"qty": D(0), "avg": px})
            pos["qty"] += sign * o["quantity"]
            pos["avg"] = px
            self.trades.append(
                {
                    "trade_id": f"T{o['order_id']}",
                    "order_id": o["order_id"],
                    "instrument_token": o["instrument_token"],
                    "transaction_type": o["transaction_type"],
                    "quantity": o["quantity"],
                    "average_price": float(px),
                    "exchange_timestamp": "2026-10-01 20:30:01",
                }
            )

    def _modify(self, b: dict[str, Any]) -> httpx.Response:
        o = self.orders.get(b["order_id"])
        if o is None or o["status"] != "open":
            return jr(
                400,
                {
                    "status": "error",
                    "errors": [{"errorCode": "UDAPI100010", "message": "Order not found"}],
                },
            )
        o["price"], o["trigger_price"], o["quantity"] = (
            D(str(b["price"])),
            D(str(b["trigger_price"])),
            b["quantity"],
        )
        self._match(o)
        return jr(200, {"status": "success", "data": {"order_id": o["order_id"]}})

    def _cancel(self, oid: str) -> httpx.Response:
        o = self.orders.get(oid)
        if o is None or o["status"] != "open":
            return jr(
                400,
                {
                    "status": "error",
                    "errors": [{"errorCode": "UDAPI100010", "message": "Order not found"}],
                },
            )
        o["status"] = "cancelled"
        return jr(200, {"status": "success", "data": {"order_id": oid}})
