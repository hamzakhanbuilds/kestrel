"""A stateful fake of the Kite Connect v3 REST API, built from the official docs.

It enforces what the real API enforces (headers, mandatory market protection, 20-char tags, error
JSON shapes, status codes) and - importantly - does *not* de-duplicate tags, like the real thing.
"""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs

import httpx

API_KEY, API_SECRET, ACCESS_TOKEN = "kitekey", "kitesecret", "tok123"
NOW_TEXT = "2026-10-01 10:00:00"

INSTRUMENTS_CSV = """instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,instrument_type,segment,exchange
738561,2885,RELIANCE,RELIANCE INDUSTRIES,0,,0,0.05,1,EQ,NSE,NSE
256265,1001,NIFTY 50,NIFTY 50,0,,0,0,1,EQ,INDICES,NSE
12345678,48225,NIFTY26OCTFUT,NIFTY,0,2026-10-27,0,0.1,75,FUT,NFO-FUT,NFO
12345679,48226,NIFTY26OCT24500CE,NIFTY,0,2026-10-27,24500,0.05,75,CE,NFO-OPT,NFO
12345680,48227,NIFTY26OCT24500PE,NIFTY,0,2026-10-27,24500,0.05,75,PE,NFO-OPT,NFO
55555555,217,CRUDEOIL26OCTFUT,CRUDEOIL,0,2026-10-19,0,1,100,FUT,MCX-FUT,MCX
99999999,9,WEIRD,WEIRD,0,,0,0.05,1,XX,NSE,NSE
"""


def err(status: int, kind: str, message: str) -> httpx.Response:
    return httpx.Response(status, json={"status": "error", "message": message, "error_type": kind})


def ok(data: Any) -> httpx.Response:
    return httpx.Response(200, text=json.dumps({"status": "success", "data": data}))


class FakeKite:
    def __init__(self) -> None:
        self.prices: dict[str, Decimal] = {"NSE:RELIANCE": Decimal("2500.00")}
        self.orders: list[dict[str, Any]] = []
        self.trades: list[dict[str, Any]] = []
        self.positions: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.holdings: list[dict[str, Any]] = []
        self.calls: list[tuple[str, str]] = []
        self.fail_next: list[
            httpx.Response | Exception
        ] = []  # scripted failures, consumed in order
        self.token_valid = True
        self.fail_only: str | None = (
            None  # e.g. "POST": scripted failures apply to matching calls only
        )
        self.margins = {"equity": {"enabled": True, "net": 150000.5, "available": {"cash": 150000.5, "live_balance": 150000.5},
                                   "utilised": {"debits": 25000.0, "m2m_unrealised": -500.0}},
                        "commodity": {"enabled": True, "net": 0, "available": {}, "utilised": {"debits": 0, "m2m_unrealised": 0}}}  # fmt: skip
        self._seq = 0
        self.transport = httpx.MockTransport(self.handle)

    # ------------------------------------------------------------------ helpers
    def _next(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}{self._seq:06d}"

    def _lot(self, exchange: str, symbol: str) -> int:
        for line in INSTRUMENTS_CSV.splitlines()[1:]:
            cols = line.split(",")
            if cols[2] == symbol and cols[11] == exchange:
                return int(cols[8])
        return 1

    def _authorised(self, request: httpx.Request) -> bool:
        return (
            self.token_valid
            and request.headers.get("X-Kite-Version") == "3"
            and request.headers.get("Authorization") == f"token {API_KEY}:{ACCESS_TOKEN}"
        )

    # ------------------------------------------------------------------ routing
    def handle(self, request: httpx.Request) -> httpx.Response:  # noqa: PLR0911, PLR0912
        path, method = request.url.path, request.method
        self.calls.append((method, path))
        if self.fail_next and (
            self.fail_only is None or f"{method} {path}".startswith(self.fail_only)
        ):
            scripted = self.fail_next.pop(0)
            if isinstance(scripted, Exception):
                raise scripted
            return scripted
        if path == "/session/token" and method == "POST":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            expected = hashlib.sha256(
                f"{API_KEY}{form['request_token']}{API_SECRET}".encode()
            ).hexdigest()
            if form.get("api_key") != API_KEY or form.get("checksum") != expected:
                return err(403, "TokenException", "Invalid `checksum`.")
            return ok({"access_token": ACCESS_TOKEN, "user_id": "AB1234"})
        if not self._authorised(request):
            return err(403, "TokenException", "Incorrect `api_key` or `access_token`.")
        if path == "/user/profile":
            return ok(
                {
                    "user_id": "AB1234",
                    "exchanges": ["NSE", "NFO", "MCX"],
                    "products": ["CNC", "MIS", "NRML"],
                }
            )
        if path == "/user/margins":
            return ok(self.margins)
        if path == "/portfolio/positions":
            return ok({"net": list(self.positions.values()), "day": []})
        if path == "/portfolio/holdings":
            return ok(self.holdings)
        if path == "/orders" and method == "GET":
            return ok(self.orders)
        if path == "/trades":
            return ok(self.trades)
        if path == "/instruments":
            return httpx.Response(200, text=INSTRUMENTS_CSV)
        if path == "/orders/regular" and method == "POST":
            return self._place({k: v[0] for k, v in parse_qs(request.content.decode()).items()})
        if path.startswith("/orders/regular/"):
            order_id = path.rsplit("/", 1)[-1]
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            return self._modify(order_id, form) if method == "PUT" else self._cancel(order_id)
        if path == "/quote":
            return ok(self._quotes(parse_qs(str(request.url.query, "ascii")).get("i", [])))
        if path.startswith("/instruments/historical/"):
            return ok({"candles": [["2026-09-30T09:15:00+0530", 2490, 2510, 2480, 2500, 12345],
                                   ["2026-10-01T09:15:00+0530", 2500, 2520, 2495, 2515, 23456]]})  # fmt: skip
        return err(404, "GeneralException", f"no route {method} {path}")

    # ------------------------------------------------------------------ orders
    def _place(self, f: dict[str, str]) -> httpx.Response:  # noqa: PLR0911
        for required in (
            "exchange",
            "tradingsymbol",
            "transaction_type",
            "order_type",
            "quantity",
            "product",
            "validity",
        ):
            if required not in f:
                return err(400, "InputException", f"`{required}` is required.")
        if len(f.get("tag", "")) > 20 or not f.get("tag", "a").isalnum():
            return err(400, "InputException", "`tag` must be alphanumeric, max 20 characters.")
        if f["order_type"] in ("MARKET", "SL-M") and f.get("market_protection") in (None, "0"):
            return err(400, "InputException", "Market orders require market_protection.")
        if f["order_type"] in ("LIMIT", "SL") and "price" not in f:
            return err(400, "InputException", "`price` is required for LIMIT orders.")
        qty = int(f["quantity"])
        if qty % self._lot(f["exchange"], f["tradingsymbol"]):
            return err(400, "InputException", "Quantity must be a multiple of the lot size.")
        if f["product"] not in ("CNC", "MIS", "NRML"):
            return err(400, "InputException", "Invalid product.")
        order = {
            "order_id": self._next("2610"), "exchange_order_id": None, "status": "OPEN", "status_message": None,
            "tradingsymbol": f["tradingsymbol"], "exchange": f["exchange"], "transaction_type": f["transaction_type"],
            "order_type": f["order_type"], "product": f["product"], "quantity": qty, "filled_quantity": 0,
            "pending_quantity": qty, "price": float(f.get("price", 0)), "trigger_price": float(f.get("trigger_price", 0)),
            "average_price": 0, "tag": f.get("tag"), "validity": f["validity"],
            "order_timestamp": NOW_TEXT, "exchange_timestamp": None,
        }  # fmt: skip
        self.orders.append(order)
        self._try_fill(order)
        return ok({"order_id": order["order_id"]})

    def _try_fill(self, order: dict[str, Any]) -> None:
        if order["status"] != "OPEN":
            return
        market = self.prices.get(f"{order['exchange']}:{order['tradingsymbol']}")
        if market is None:
            return
        buy = order["transaction_type"] == "BUY"
        price = Decimal(str(order["price"]))
        marketable = (
            order["order_type"] == "MARKET"
            or (buy and price >= market)
            or (not buy and price <= market)
        )
        if not marketable:
            return
        qty = order["quantity"]
        order.update(status="COMPLETE", filled_quantity=qty, pending_quantity=0, average_price=float(market),
                     exchange_timestamp=NOW_TEXT)  # fmt: skip
        self.trades.append({"trade_id": self._next("T"), "order_id": order["order_id"], "exchange_order_id": "X1",
                            "tradingsymbol": order["tradingsymbol"], "exchange": order["exchange"],
                            "transaction_type": order["transaction_type"], "quantity": qty,
                            "average_price": float(market), "fill_timestamp": NOW_TEXT,
                            "exchange_timestamp": NOW_TEXT})  # fmt: skip
        key = (order["exchange"], order["tradingsymbol"], order["product"])
        pos = self.positions.setdefault(key, {"tradingsymbol": key[1], "exchange": key[0], "product": key[2], "quantity": 0,
                                              "average_price": float(market), "last_price": float(market), "multiplier": 1})  # fmt: skip
        pos["quantity"] += qty if buy else -qty
        pos["last_price"] = float(market)

    def _modify(self, order_id: str, f: dict[str, str]) -> httpx.Response:
        order = next((o for o in self.orders if o["order_id"] == order_id), None)
        if order is None or order["status"] != "OPEN":
            return err(400, "InputException", "Order cannot be modified.")
        if "price" in f:
            order["price"] = float(f["price"])
        if "quantity" in f:
            order["quantity"] = int(f["quantity"])
            order["pending_quantity"] = order["quantity"] - order["filled_quantity"]
        if "trigger_price" in f:
            order["trigger_price"] = float(f["trigger_price"])
        self._try_fill(order)
        return ok({"order_id": order_id})

    def _cancel(self, order_id: str) -> httpx.Response:
        order = next((o for o in self.orders if o["order_id"] == order_id), None)
        if order is None:
            return err(400, "OrderException", "Order not found.")
        if order["status"] == "OPEN":
            order["status"] = "CANCELLED"
        return ok({"order_id": order_id})

    def _quotes(self, names: list[str]) -> dict[str, Any]:
        out = {}
        for name in names:
            px = self.prices.get(name)
            if px is not None:
                out[name] = {"instrument_token": 1, "last_price": float(px), "timestamp": NOW_TEXT, "volume": 1000,
                             "depth": {"buy": [{"price": float(px - Decimal("0.05")), "quantity": 50}],
                                       "sell": [{"price": float(px + Decimal("0.05")), "quantity": 50}]}}  # fmt: skip
        return out
