"""A stateful fake of a CCXT async exchange (unified API), with Binance-like spot behaviour.

It returns numbers as decimal strings, as a real exchange configured with ``number = str`` does, and
raises the *real* ``ccxt.base.errors`` classes so the adapter's error mapping is exercised against
the genuine hierarchy.
"""

from __future__ import annotations

import itertools
from decimal import Decimal as D
from typing import Any

from ccxt.base import errors as E

NOW_MS = 1_790_866_800_000  # 2026-10-01T15:00:00Z


def market(symbol: str, base: str, quote: str, *, spot: bool = True, active: bool = True,
           tick: str = "0.01", step: str = "0.0001", min_amount: str = "0.0001") -> dict[str, Any]:  # fmt: skip
    return {
        "id": symbol.replace("/", ""), "symbol": symbol, "base": base, "quote": quote, "spot": spot,
        "swap": not spot, "active": active,
        "precision": {"price": tick, "amount": step},
        "limits": {"amount": {"min": min_amount}, "cost": {"min": "5"}},
    }  # fmt: skip


class FakeCcxtExchange:
    id = "fakex"

    def __init__(self) -> None:
        self.enableRateLimit = True
        self.precisionMode = 4
        self.number: Any = str
        self.options: dict[str, Any] = {}
        self.has: dict[str, Any] = {
            "fetchStatus": True, "editOrder": True, "fetchClosedOrders": True,
            "fetchCanceledOrders": False, "createStopOrder": True,
        }  # fmt: skip
        self.markets: dict[str, dict[str, Any]] = {}
        self.balances: dict[str, D] = {"USDT": D("50000"), "BTC": D("0.5"), "DUST": D("0.0001")}
        self.prices: dict[str, tuple[D, D]] = {  # symbol -> (bid, ask)
            "BTC/USDT": (D("60000.00"), D("60001.00")),
            "ETH/USDT": (D("3000.00"), D("3000.50")),
        }
        self.orders: dict[str, dict[str, Any]] = {}
        self.trades: list[dict[str, Any]] = []
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.fail_next: list[Exception] = []
        self.fail_only: str | None = None
        self.accept_then_fail: Exception | None = None  # order is created, then the call raises
        self.unique_client_ids = True
        self.status = {"status": "ok"}
        self.closed = False
        self._ids = itertools.count(1000)
        self._tids = itertools.count(1)
        self.credentials_ok = True

    # ------------------------------------------------------------------ helpers
    def _maybe_fail(self, name: str) -> None:
        self.calls.append((name, ()))
        if self.fail_next and (self.fail_only is None or self.fail_only == name):
            raise self.fail_next.pop(0)
        if not self.credentials_ok and name not in ("load_markets", "fetch_time"):
            raise E.AuthenticationError('fakex {"code":-2015,"msg":"Invalid API-key"}')

    def _row(self, o: dict[str, Any]) -> dict[str, Any]:
        row = {k: (str(v) if isinstance(v, D) else v) for k, v in o.items()}
        row["remaining"] = str(o["amount"] - o["filled"])
        return row

    def _fill(self, o: dict[str, Any], qty: D, price: D) -> None:
        base, quote = o["symbol"].split("/")
        sign = 1 if o["side"] == "buy" else -1
        self.balances[base] = self.balances.get(base, D(0)) + sign * qty
        self.balances[quote] = self.balances.get(quote, D(0)) - sign * qty * price
        prev = o["filled"]
        o["filled"] = prev + qty
        o["average"] = (o["average"] * prev + price * qty) / o["filled"] if o["average"] else price
        o["status"] = "closed" if o["filled"] >= o["amount"] else "open"
        o["lastUpdateTimestamp"] = NOW_MS + 1
        self.trades.append({
            "id": str(next(self._tids)), "order": o["id"], "symbol": o["symbol"], "side": o["side"],
            "amount": str(qty), "price": str(price), "timestamp": NOW_MS + 1,
            "fee": {"cost": str(qty * price * D("0.001")), "currency": quote},
        })  # fmt: skip

    def _match(self, o: dict[str, Any]) -> None:
        bid, ask = self.prices[o["symbol"]]
        buy = o["side"] == "buy"
        if o["type"] == "market":
            self._fill(o, o["amount"], ask if buy else bid)
        elif o["type"] == "limit" and o.get("triggerPrice") is None:
            if buy and o["price"] >= ask:
                self._fill(o, o["amount"], ask)
            elif not buy and o["price"] <= bid:
                self._fill(o, o["amount"], bid)

    # ------------------------------------------------------------------ unified API
    async def load_markets(self) -> dict[str, Any]:
        self._maybe_fail("load_markets")
        self.markets = {
            "BTC/USDT": market("BTC/USDT", "BTC", "USDT", min_amount="0.0001"),
            "ETH/USDT": market("ETH/USDT", "ETH", "USDT", step="0.001", min_amount="0.001"),
            "DUST/USDT": market("DUST/USDT", "DUST", "USDT"),
            "BTC/USDT:USDT": market("BTC/USDT:USDT", "BTC", "USDT", spot=False),
            "XYZ/FDUSD": market("XYZ/FDUSD", "XYZ", "FDUSD"),
            "OLD/USDT": market("OLD/USDT", "OLD", "USDT", active=False),
        }
        return self.markets

    async def close(self) -> None:
        self.closed = True

    async def fetch_time(self) -> int:
        self._maybe_fail("fetch_time")
        return NOW_MS

    async def fetch_status(self) -> dict[str, Any]:
        self._maybe_fail("fetch_status")
        return dict(self.status)

    async def fetch_balance(self) -> dict[str, Any]:
        self._maybe_fail("fetch_balance")
        locked = {}
        for o in self.orders.values():
            if o["status"] == "open" and o["side"] == "buy" and o["price"]:
                quote = o["symbol"].split("/")[1]
                locked[quote] = locked.get(quote, D(0)) + (o["amount"] - o["filled"]) * o["price"]
        total = {a: str(v) for a, v in self.balances.items() if v}
        free = {a: str(v - locked.get(a, D(0))) for a, v in self.balances.items() if v}
        return {"total": total, "free": free, "used": {}}

    async def fetch_tickers(self, symbols: list[str] | None = None) -> dict[str, Any]:
        self._maybe_fail("fetch_tickers")
        out = {}
        for symbol, (bid, ask) in self.prices.items():
            if symbols is None or symbol in symbols:
                out[symbol] = {"symbol": symbol, "bid": str(bid), "ask": str(ask),
                               "last": str((bid + ask) / 2), "timestamp": NOW_MS}  # fmt: skip
        return out

    async def create_order(self, symbol: str, type: str, side: str, amount: Any,  # noqa: A002
                           price: Any = None, params: dict[str, Any] | None = None) -> dict[str, Any]:  # fmt: skip
        self._maybe_fail("create_order")
        params = params or {}
        if symbol not in self.markets:
            raise E.BadSymbol(f"fakex does not have market symbol {symbol}")
        if not isinstance(amount, str) or (price is not None and not isinstance(price, str)):
            raise AssertionError(
                "the adapter must send amount/price as decimal strings, not floats"
            )
        ref = params.get("clientOrderId")
        if (
            self.unique_client_ids
            and ref
            and any(
                o["clientOrderId"] == ref and o["status"] == "open" for o in self.orders.values()
            )
        ):
            raise E.DuplicateOrderId("fakex duplicate clientOrderId")
        qty = D(amount)
        base, quote = symbol.split("/")
        if side == "sell" and self.balances.get(base, D(0)) < qty:
            raise E.InsufficientFunds("fakex insufficient balance")
        if side == "buy" and price is not None and self.balances.get(quote, D(0)) < qty * D(price):
            raise E.InsufficientFunds("fakex insufficient balance")
        oid = str(next(self._ids))
        order = {
            "id": oid, "clientOrderId": ref, "timestamp": NOW_MS, "lastUpdateTimestamp": NOW_MS,
            "symbol": symbol, "type": type, "timeInForce": params.get("timeInForce"), "side": side,
            "price": D(price) if price is not None else None,
            "triggerPrice": D(params["triggerPrice"]) if "triggerPrice" in params else None,
            "amount": qty, "filled": D(0), "average": None, "status": "open",
        }  # fmt: skip
        self.orders[oid] = order
        self._match(order)
        if self.accept_then_fail is not None:
            err, self.accept_then_fail = self.accept_then_fail, None
            raise err
        return self._row(order)

    async def cancel_order(self, id: str, symbol: str | None = None,  # noqa: A002
                           params: dict[str, Any] | None = None) -> dict[str, Any]:  # fmt: skip
        self._maybe_fail("cancel_order")
        order = self.orders.get(str(id))
        if order is None or order["status"] != "open":
            raise E.OrderNotFound("fakex Unknown order sent")
        order["status"] = "canceled"
        return self._row(order)

    async def edit_order(self, id: str, symbol: str, type: str, side: str,  # noqa: A002
                         amount: Any = None, price: Any = None,
                         params: dict[str, Any] | None = None) -> dict[str, Any]:  # fmt: skip
        self._maybe_fail("edit_order")
        old = self.orders.get(str(id))
        if old is None or old["status"] != "open":
            raise E.OrderNotFound("fakex Unknown order sent")
        old["status"] = "canceled"
        new = dict(old, id=str(next(self._ids)), amount=D(amount), price=D(price),
                   filled=D(0), average=None, status="open")  # fmt: skip
        self.orders[new["id"]] = new
        self._match(new)
        return self._row(new)

    async def fetch_order(self, id: str, symbol: str | None = None,  # noqa: A002
                          params: dict[str, Any] | None = None) -> dict[str, Any]:  # fmt: skip
        self._maybe_fail("fetch_order")
        order = self.orders.get(str(id))
        if order is None:
            raise E.OrderNotFound("fakex Order does not exist")
        return self._row(order)

    async def fetch_open_orders(self, symbol: str | None = None, since: int | None = None,
                                limit: int | None = None) -> list[dict[str, Any]]:  # fmt: skip
        self._maybe_fail("fetch_open_orders")
        return [self._row(o) for o in self.orders.values()
                if o["status"] == "open" and symbol in (None, o["symbol"])]  # fmt: skip

    async def fetch_closed_orders(self, symbol: str | None = None, since: int | None = None,
                                  limit: int | None = None) -> list[dict[str, Any]]:  # fmt: skip
        self._maybe_fail("fetch_closed_orders")
        return [self._row(o) for o in self.orders.values()
                if o["status"] in ("closed", "canceled") and symbol in (None, o["symbol"])]  # fmt: skip

    async def fetch_my_trades(self, symbol: str | None = None, since: int | None = None,
                              limit: int | None = None) -> list[dict[str, Any]]:  # fmt: skip
        self._maybe_fail("fetch_my_trades")
        return [
            t
            for t in self.trades
            if symbol in (None, t["symbol"]) and t["timestamp"] >= (since or 0)
        ]

    async def fetch_ohlcv(self, symbol: str, timeframe: str = "1m", since: int | None = None,
                          limit: int | None = None) -> list[list[Any]]:  # fmt: skip
        self._maybe_fail("fetch_ohlcv")
        day = 86_400_000
        start = (since or 0) // day * day
        rows: list[list[Any]] = []
        for i in range(10):
            ts = start + i * day
            if ts < (since or 0) or len(rows) >= (limit or 1000):
                continue
            px = D("60000") + i * 10
            rows.append([ts, str(px), str(px + 50), str(px - 50), str(px + 5), "12.5"])
        return rows
