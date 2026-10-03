"""A stateful fake of the Tradier brokerage REST API (sandbox-like), served via httpx.MockTransport."""

from __future__ import annotations

import itertools
from decimal import Decimal as D
from typing import Any
from urllib.parse import parse_qs

import httpx

TOKEN, ACCOUNT = "tradier-test-token", "VA000001"
STAMP = "2026-10-01T15:00:00.000Z"


def jr(status: int, body: Any) -> httpx.Response:
    return httpx.Response(status, json=body)


def collapse(items: list[dict[str, Any]]) -> Any:
    return "null" if not items else (items[0] if len(items) == 1 else items)


class FakeTradier:
    def __init__(self) -> None:
        self.quotes = {
            "AAPL": {
                "bid": D("189.30"),
                "ask": D("189.35"),
                "last": D("189.32"),
                "exchange": "Q",
                "type": "stock",
            },
            "SPY": {
                "bid": D("450.00"),
                "ask": D("450.05"),
                "last": D("450.02"),
                "exchange": "P",
                "type": "etf",
            },
            "OTC": {
                "bid": D("1.00"),
                "ask": D("1.10"),
                "last": D("1.05"),
                "exchange": "U",
                "type": "stock",
            },
            "XYZW": {
                "bid": D("5"),
                "ask": D("5.1"),
                "last": D("5.05"),
                "exchange": "Q",
                "type": "option",
            },
        }
        self.etb = {"AAPL"}
        self.orders: dict[str, dict[str, Any]] = {}
        self.positions: dict[str, dict[str, D]] = {}
        self.calls: list[tuple[str, str]] = []
        self.bodies: list[dict[str, Any]] = []
        self.fail_next: list[httpx.Response | Exception] = []
        self.fail_only: str | None = None
        self.accept_then_drop = False
        self.partial = False  # fill marketable orders in two steps
        self._ids = itertools.count(1000)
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
            return jr(401, {"fault": {"faultstring": "Invalid Access Token"}})
        query = dict(request.url.params)
        form = (
            {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            if request.content
            else {}
        )
        path = path.removeprefix("/v1")
        if path == "/user/profile":
            return jr(200, {"profile": {"id": "id-1", "account": {"account_number": ACCOUNT}}})
        if path == f"/accounts/{ACCOUNT}/balances":
            return jr(
                200,
                {
                    "balances": {
                        "total_equity": 100050.25,
                        "total_cash": 60000.5,
                        "market_value": 40049.75,
                        "margin": {"stock_buying_power": 120000.0},
                    }
                },
            )
        if path == f"/accounts/{ACCOUNT}/positions":
            rows = [
                {
                    "symbol": s,
                    "quantity": float(p["qty"]),
                    "cost_basis": float(p["qty"] * p["avg"]),
                    "id": 1,
                    "date_acquired": STAMP,
                }
                for s, p in self.positions.items()
                if p["qty"] != 0
            ]
            return jr(200, {"positions": {"position": collapse(rows)} if rows else "null"})
        if path == f"/accounts/{ACCOUNT}/orders" and method == "GET":
            rows = [self._row(o) for o in self.orders.values()]
            return jr(200, {"orders": {"order": collapse(rows)} if rows else "null"})
        if path == f"/accounts/{ACCOUNT}/orders" and method == "POST":
            return self._create(form)
        if path.startswith(f"/accounts/{ACCOUNT}/orders/"):
            return self._order_route(method, path.rsplit("/", 1)[1], form)
        if path == "/markets/quotes":
            wanted = query["symbols"].split(",")
            rows = [self._quote_row(s) for s in wanted if s in self.quotes]
            body: dict[str, Any] = {"quotes": {"quote": collapse(rows)}}
            missing = [s for s in wanted if s not in self.quotes]
            if missing:
                body["quotes"]["unmatched_symbols"] = {"symbol": missing}
            return jr(200, body)
        if path == "/markets/etb":
            return jr(200, {"securities": {"security": [{"symbol": s} for s in sorted(self.etb)]}})
        if path == "/markets/history":
            days = [
                {
                    "date": f"2026-09-{20 + i:02d}",
                    "open": 189.0 + i,
                    "high": 191.0 + i,
                    "low": 188.0 + i,
                    "close": 190.0 + i,
                    "volume": 1000000 + i,
                }
                for i in range(1, 5)
            ]
            return jr(200, {"history": {"day": days}})
        return jr(404, {"errors": {"error": [f"unknown route {method} {path}"]}})

    def _quote_row(self, s: str) -> dict[str, Any]:
        q = self.quotes[s]
        return {
            "symbol": s,
            "last": float(q["last"]),
            "bid": float(q["bid"]),
            "ask": float(q["ask"]),
            "bidsize": 3,
            "asksize": 4,
            "exchange": q["exchange"],
            "type": q["type"],
            "trade_date": 1790866800000,
        }

    @staticmethod
    def _row(o: dict[str, Any]) -> dict[str, Any]:
        row = {k: v for k, v in o.items() if not k.startswith("_")}
        for k in (
            "quantity",
            "exec_quantity",
            "price",
            "stop_price",
            "avg_fill_price",
            "last_fill_price",
            "last_fill_quantity",
        ):
            if row.get(k) is not None:
                row[k] = float(row[k])
        row["remaining_quantity"] = float(o["quantity"] - o["exec_quantity"])
        return row

    def _create(self, f: dict[str, Any]) -> httpx.Response:
        sym, side, qty = f["symbol"], f["side"], D(f["quantity"])
        held = self.positions.get(sym, {"qty": D(0)})["qty"]
        if side == "sell" and held < qty:
            return jr(
                400,
                {
                    "errors": {
                        "error": ["Order rejected: not enough shares to sell; use sell_short"]
                    }
                },
            )
        if side == "sell_short" and held > 0:
            return jr(
                400,
                {"errors": {"error": ["Order rejected: you hold this position long; use sell"]}},
            )
        if side == "buy" and held < 0:
            return jr(
                400, {"errors": {"error": ["Order rejected: you are short; use buy_to_cover"]}}
            )
        if side not in ("buy", "sell", "sell_short", "buy_to_cover") or f["type"] not in (
            "market",
            "limit",
            "stop",
            "stop_limit",
        ):
            return jr(400, {"errors": {"error": ["Invalid parameter"]}})
        oid = str(next(self._ids))
        order: dict[str, Any] = {
            "id": oid,
            "type": f["type"],
            "symbol": sym,
            "side": side,
            "quantity": qty,
            "status": "open",
            "duration": f["duration"],
            "price": D(f["price"]) if "price" in f else None,
            "stop_price": D(f["stop"]) if "stop" in f else None,
            "avg_fill_price": None,
            "exec_quantity": D(0),
            "last_fill_price": None,
            "last_fill_quantity": None,
            "create_date": STAMP,
            "transaction_date": STAMP,
            "class": "equity",
            "tag": f.get("tag"),
        }
        self.orders[oid] = order
        self.bodies.append(dict(f))
        self._match(order)
        if self.accept_then_drop:
            self.accept_then_drop = False
            raise httpx.ReadTimeout("response lost")
        return jr(200, {"order": {"id": int(oid), "status": "ok"}})

    def _match(self, o: dict[str, Any]) -> None:
        q = self.quotes[o["symbol"]]
        buy = o["side"].startswith("buy")
        px = q["ask"] if buy else q["bid"]
        marketable = o["type"] == "market" or (
            o["type"] == "limit"
            and o["price"] is not None
            and (o["price"] >= q["ask"] if buy else o["price"] <= q["bid"])
        )
        if marketable and o["status"] in ("open", "partially_filled"):
            qty = o["quantity"] - o["exec_quantity"]
            step = qty / 2 if self.partial and o["exec_quantity"] == 0 else qty
            self._fill(o, step, px)

    def _fill(self, o: dict[str, Any], qty: D, px: D) -> None:
        prev = o["exec_quantity"]
        o["exec_quantity"] = prev + qty
        o["avg_fill_price"] = ((o["avg_fill_price"] or D(0)) * prev + px * qty) / o["exec_quantity"]
        o["last_fill_price"], o["last_fill_quantity"] = px, qty
        o["status"] = "filled" if o["exec_quantity"] >= o["quantity"] else "partially_filled"
        sign = 1 if o["side"].startswith("buy") else -1
        pos = self.positions.setdefault(o["symbol"], {"qty": D(0), "avg": px})
        pos["qty"] += sign * qty
        pos["avg"] = px

    def finish_partial(self, oid: str) -> None:
        o = self.orders[oid]
        q = self.quotes[o["symbol"]]
        self._fill(
            o,
            o["quantity"] - o["exec_quantity"],
            q["ask"] if o["side"].startswith("buy") else q["bid"],
        )

    def _order_route(self, method: str, oid: str, form: dict[str, Any]) -> httpx.Response:
        o = self.orders.get(oid)
        if o is None:
            return jr(404, {"errors": {"error": ["Order not found"]}})
        if method == "GET":
            return jr(200, {"order": self._row(o)})
        if o["status"] not in ("open", "partially_filled"):
            return jr(400, {"errors": {"error": ["Order is not cancelable/changeable"]}})
        if method == "DELETE":
            o["status"] = "canceled"
        else:
            for k_form, k in (("price", "price"), ("stop", "stop_price")):
                if k_form in form:
                    o[k] = D(form[k_form])
            self._match(o)
        return jr(200, {"order": {"id": int(oid), "status": "ok"}})
