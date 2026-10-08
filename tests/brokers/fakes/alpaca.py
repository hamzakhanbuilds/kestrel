"""A stateful fake of the Alpaca Trading + Market Data REST APIs and the trade_updates websocket."""

from __future__ import annotations

import asyncio
import itertools
import json
from decimal import Decimal
from typing import Any

import httpx

KEY_ID, SECRET = "PKTEST", "secret-for-tests"
STAMP = "2026-10-01T15:00:00.123456789Z"  # nine fractional digits, as Alpaca sends them

ASSETS = [
    {"id": "a1", "class": "us_equity", "exchange": "NASDAQ", "symbol": "AAPL", "name": "Apple", "status": "active",
     "tradable": True, "shortable": True, "easy_to_borrow": True, "fractionable": True},
    {"id": "a2", "class": "us_equity", "exchange": "NYSE", "symbol": "IBM", "name": "IBM", "status": "active",
     "tradable": True, "shortable": False, "easy_to_borrow": False, "fractionable": False},
    {"id": "a3", "class": "us_equity", "exchange": "ARCA", "symbol": "SPY", "name": "SPDR", "status": "active",
     "tradable": True, "shortable": True, "easy_to_borrow": True, "fractionable": True},
    {"id": "a4", "class": "us_equity", "exchange": "OTC", "symbol": "OTCX", "name": "otc", "status": "active", "tradable": True},
    {"id": "a5", "class": "us_equity", "exchange": "NYSE", "symbol": "DEAD", "name": "delisted", "status": "inactive", "tradable": False},
    {"id": "c1", "class": "crypto", "exchange": "CRYPTO", "symbol": "BTC/USD", "name": "Bitcoin", "status": "active",
     "tradable": True, "min_order_size": "0.0001", "min_trade_increment": "0.0001", "price_increment": "1"},
]  # fmt: skip


def jerr(status: int, code: int, message: str) -> httpx.Response:
    return httpx.Response(status, json={"code": code, "message": message})


class FakeAlpaca:
    def __init__(self) -> None:
        self.crypto_queries: list[dict[str, str]] = []
        self.option_queries: list[dict[str, str]] = []
        self.prices = {
            "AAPL": Decimal("189.35"),
            "IBM": Decimal("150.00"),
            "SPY": Decimal("450.00"),
        }
        self.orders: dict[str, dict[str, Any]] = {}
        self.activities: list[dict[str, Any]] = []
        self.positions: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, str]] = []
        self.fail_next: list[httpx.Response | Exception] = []
        self.fail_only: str | None = None
        self.enforce_unique_client_id = True
        self.account = {"id": "acc1", "account_number": "PA123", "status": "ACTIVE", "currency": "USD",
                        "equity": "100000.50", "cash": "60000.25", "buying_power": "200001.00", "initial_margin": "10000.00",
                        "trading_blocked": False, "account_blocked": False}  # fmt: skip
        self.clock = {"is_open": True, "next_open": "2026-10-02T13:30:00Z"}
        self.bar_pages = 2
        self._ids = itertools.count(1)
        self.transport = httpx.MockTransport(self.handle)

    # ------------------------------------------------------------------ routing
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
        if (
            request.headers.get("APCA-API-KEY-ID") != KEY_ID
            or request.headers.get("APCA-API-SECRET-KEY") != SECRET
        ):
            return jerr(403, 40110000, "forbidden.")
        query = dict(request.url.params)
        body = json.loads(request.content) if request.content else {}
        if path == "/v2/account":
            return httpx.Response(200, json=self.account)
        if path == "/v2/clock":
            return httpx.Response(200, json=self.clock)
        if path == "/v2/assets":
            return httpx.Response(
                200, json=[a for a in ASSETS if a["class"] == query.get("asset_class", a["class"])]
            )
        if path == "/v2/positions":
            return httpx.Response(200, json=list(self.positions.values()))
        if path == "/v2/orders" and method == "POST":
            return self._place(body)
        if path == "/v2/orders" and method == "GET":
            rows = [
                o
                for o in self.orders.values()
                if o["status"] in ("new", "partially_filled", "accepted", "pending_new")
            ]
            return httpx.Response(200, json=rows)
        if path == "/v2/orders:by_client_order_id":
            found = next(
                (
                    o
                    for o in self.orders.values()
                    if o["client_order_id"] == query.get("client_order_id")
                ),
                None,
            )
            return (
                httpx.Response(200, json=found) if found else jerr(404, 40410000, "order not found")
            )
        if path.startswith("/v2/orders/"):
            order = self.orders.get(path.rsplit("/", 1)[-1])
            if order is None:
                return jerr(404, 40410000, "order not found")
            if method == "GET":
                return httpx.Response(200, json=order)
            if method == "DELETE":
                if order["status"] not in ("new", "partially_filled", "accepted", "pending_new"):
                    return jerr(422, 42210000, "order is not cancelable")
                order["status"] = "canceled"
                return httpx.Response(204)
            if method == "PATCH":
                return self._replace(order, body)
        if path == "/v2/account/activities/FILL":
            return httpx.Response(200, json=self.activities)
        if path == "/v2/stocks/snapshots":
            out = {}
            for sym in query["symbols"].split(","):
                if sym in self.prices:
                    px = self.prices[sym]
                    out[sym] = {"latestTrade": {"t": STAMP, "p": float(px), "s": 100},
                                "latestQuote": {"t": STAMP, "bp": float(px - Decimal("0.01")), "bs": 2, "ap": float(px + Decimal("0.01")), "as": 3}}  # fmt: skip
            return httpx.Response(200, json=out)
        if path == "/v1beta3/crypto/us/snapshots":  # documented shape: symbols under "snapshots"
            self.crypto_queries.append(dict(query))
            snaps = {}
            for sym in query["symbols"].split(","):
                px = self.prices.get(sym, Decimal("65000"))
                snaps[sym] = {"latestTrade": {"t": STAMP, "p": float(px), "s": 0.01},
                              "latestQuote": {"t": STAMP, "bp": float(px - 5), "bs": 0.5, "ap": float(px + 5), "as": 0.4}}  # fmt: skip
            return httpx.Response(200, json={"snapshots": snaps})
        if path == "/v1beta3/crypto/us/bars":
            self.crypto_queries.append(dict(query))
            bars = [{"t": f"2026-09-{d:02d}T00:00:00Z", "o": 64000 + d, "h": 64500 + d, "l": 63500 + d,
                     "c": 64200 + d, "v": 12.5, "n": 40, "vw": 64100} for d in (29, 30)]  # fmt: skip
            return httpx.Response(
                200, json={"bars": {query["symbols"]: bars}, "next_page_token": None}
            )
        if path == "/v2/options/contracts":  # documented shape, 2026-10-09
            token = request.url.params.get("page_token")
            rows = [
                {"symbol": "AAPL261120C00200000", "underlying_symbol": "AAPL", "root_symbol": "AAPL",
                 "strike_price": "200", "expiration_date": "2026-11-20", "type": "call",
                 "size": "100", "multiplier": "100", "tradable": True, "style": "american"},
                {"symbol": "AAPL261120C00190000", "underlying_symbol": "AAPL", "root_symbol": "AAPL",
                 "strike_price": "190", "expiration_date": "2026-11-20", "type": "call",
                 "size": "100", "multiplier": "100", "tradable": True, "style": "american"},
            ]  # fmt: skip
            if token is None:
                return httpx.Response(
                    200, json={"option_contracts": rows[:1], "next_page_token": "p2"}
                )
            rows += [
                {"symbol": "AAPL261120C00210000", "underlying_symbol": "AAPL", "strike_price": "210",
                 "expiration_date": "2026-11-20", "type": "call", "multiplier": "100", "tradable": False},
                {"symbol": "AAPL261120C00220000", "underlying_symbol": "AAPL", "strike_price": "220",
                 "expiration_date": "2026-11-20", "type": "call", "multiplier": "100", "tradable": True},
            ]  # fmt: skip
            return httpx.Response(200, json={"option_contracts": rows[1:], "next_page_token": None})
        if path == "/v1beta1/options/snapshots/AAPL":
            self.option_queries.append(dict(request.url.params))
            snaps = {
                "AAPL261120C00200000": {"latestQuote": {"bp": 1.95, "ap": 2.0, "t": "2026-10-01T14:59:58Z"},
                                        "impliedVolatility": 0.27},
                "AAPL261120C00190000": {"latestQuote": {"bp": 5.0, "ap": 5.05, "t": "2026-10-01T14:59:57Z"},
                                        "impliedVolatility": 0.26},
                "AAPL261120C00210000": {"latestQuote": {"bp": 0.9, "ap": 1.0, "t": "2026-10-01T14:59:57Z"}},
            }  # fmt: skip
            return httpx.Response(
                200, json={"snapshots": snaps, "next_page_token": None}
            )  # 220 has none
        if path == "/v2/stocks/bars":
            page = int(query.get("page_token", "1"))
            bars = [
                {
                    "t": f"2026-09-{28 + page:02d}T04:00:00Z",
                    "o": 189.1,
                    "h": 190.2,
                    "l": 188.3,
                    "c": 189.9,
                    "v": 1234567,
                    "n": 10,
                    "vw": 189.5,
                }
            ]
            payload: dict[str, Any] = {
                "bars": {query["symbols"]: bars},
                "next_page_token": str(page + 1) if page < self.bar_pages else None,
            }
            return httpx.Response(200, json=payload)
        return jerr(404, 40410000, f"no route {method} {path}")

    # ------------------------------------------------------------------ orders
    def _place(self, b: dict[str, Any]) -> httpx.Response:  # noqa: PLR0911
        for required in ("symbol", "side", "type", "time_in_force"):
            if required not in b:
                return jerr(422, 42210000, f"{required} is required")
        if "qty" not in b and "notional" not in b:
            return jerr(422, 42210000, "qty or notional is required")
        if b["type"] in ("limit", "stop_limit") and "limit_price" not in b:
            return jerr(422, 42210000, "limit_price is required for limit orders")
        if b["type"] == "trailing_stop" and "trail_price" not in b and "trail_percent" not in b:
            return jerr(422, 42210000, "trail_price or trail_percent is required")
        if len(b.get("client_order_id", "")) > 128:
            return jerr(422, 42210000, "client_order_id must be at most 128 characters")
        if self.enforce_unique_client_id and any(
            o["client_order_id"] == b.get("client_order_id") for o in self.orders.values()
        ):
            return jerr(422, 40010001, "client_order_id must be unique")
        if b["symbol"] not in self.prices and "/" not in b["symbol"]:
            return jerr(422, 40410000, f"asset {b['symbol']} not found")
        if "/" in b["symbol"] and b["time_in_force"] not in ("gtc", "ioc"):
            return jerr(422, 42210000, "invalid crypto time_in_force")
        oid = f"ord-{next(self._ids):04d}"
        order = {"id": oid, "client_order_id": b.get("client_order_id", f"auto-{oid}"), "symbol": b["symbol"], "qty": b["qty"],
                 "filled_qty": "0", "filled_avg_price": None, "limit_price": b.get("limit_price"), "stop_price": b.get("stop_price"),
                 "side": b["side"], "type": b["type"], "time_in_force": b["time_in_force"], "status": "new",
                 "submitted_at": STAMP, "updated_at": STAMP, "asset_class": "crypto" if "/" in b["symbol"] else "us_equity",
                 "replaces": None, "replaced_by": None}  # fmt: skip
        self.orders[oid] = order
        self._try_fill(order)
        return httpx.Response(200, json=order)

    def _try_fill(self, order: dict[str, Any]) -> None:
        market = self.prices.get(order["symbol"])
        if order["status"] != "new" or market is None:
            return
        buy = order["side"] == "buy"
        limit = Decimal(order["limit_price"]) if order["limit_price"] else None
        if (
            order["type"] != "market"
            and limit is not None
            and not ((buy and limit >= market) or (not buy and limit <= market))
        ):
            return
        qty = Decimal(order["qty"])
        order.update(
            status="filled", filled_qty=order["qty"], filled_avg_price=str(market), updated_at=STAMP
        )
        self.activities.append({"id": f"act-{order['id']}", "activity_type": "FILL", "type": "fill", "transaction_time": STAMP,
                                "price": str(market), "qty": order["qty"], "side": order["side"], "symbol": order["symbol"],
                                "order_id": order["id"], "leaves_qty": "0", "cum_qty": order["qty"]})  # fmt: skip
        pos = self.positions.setdefault(order["symbol"].replace("/", ""), {
            "symbol": order["symbol"].replace("/", ""), "qty": "0", "side": "long", "avg_entry_price": str(market),
            "current_price": str(market), "unrealized_pl": "0", "asset_class": order["asset_class"],
            "exchange": "NASDAQ" if order["symbol"] == "AAPL" else "NYSE"})  # fmt: skip
        new_qty = Decimal(pos["qty"]) + (qty if buy else -qty)
        pos["qty"], pos["side"] = str(abs(new_qty)), "short" if new_qty < 0 else "long"
        if new_qty == 0:
            self.positions.pop(order["symbol"].replace("/", ""))

    def _replace(self, order: dict[str, Any], b: dict[str, Any]) -> httpx.Response:
        if order["status"] not in ("new", "partially_filled", "accepted"):
            return jerr(422, 42210000, "order is not replaceable")
        new_id = f"ord-{next(self._ids):04d}"
        child = {**order, "id": new_id, "client_order_id": f"child-{new_id}", "replaces": order["id"], "replaced_by": None,
                 "qty": b.get("qty", order["qty"]), "limit_price": b.get("limit_price", order["limit_price"]),
                 "stop_price": b.get("stop_price", order["stop_price"]), "status": "new"}  # fmt: skip
        order.update(status="replaced", replaced_by=new_id)
        self.orders[new_id] = child
        self._try_fill(child)
        return httpx.Response(200, json=child)


class FakeSocket:
    """Stands in for a websocket: ``push`` queues frames; ``recv`` returns them (bytes, like Alpaca)."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.closed = False
        self._q: asyncio.Queue[str | bytes | Exception] = asyncio.Queue()

    def push(self, message: dict[str, Any] | Exception, *, binary: bool = True) -> None:
        if isinstance(message, Exception):
            self._q.put_nowait(message)
        else:
            raw = json.dumps(message)
            self._q.put_nowait(raw.encode() if binary else raw)

    async def send(self, message: str) -> None:
        self.sent.append(json.loads(message))

    async def recv(self) -> str | bytes:
        item = await self._q.get()
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self) -> None:
        self.closed = True
