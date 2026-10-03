"""A stateful fake MT5 bridge (netting account) that behaves like the terminal for the calls the adapter makes."""

from __future__ import annotations

import itertools
import json
from decimal import Decimal as D
from typing import Any

from bot.brokers.base import AmbiguousError, TransientError
from bot.brokers.mt5 import adapter as a
from bot.core.dataio import parse_json

MAGIC = 777
NOW_MS = 1_790_000_000_000
POINT = D("0.00001")


def sym(name: str) -> dict[str, Any]:
    return {
        "name": name,
        "digits": 5,
        "point": 0.00001,
        "trade_tick_size": 0.00001,
        "trade_contract_size": 100000.0,
        "volume_min": 0.01,
        "volume_step": 0.01,
        "volume_max": 100.0,
        "currency_base": name[:3],
        "currency_profit": name[3:6],
        "path": ("Metals\\" if name.startswith("XAU") else "Forex\\") + name,
        "filling_mode": 3,
    }


class FakeMt5Bridge:
    def __init__(self, *, margin_mode: int = 0, trade_allowed: bool = True) -> None:
        self.symbols = {
            "EURUSD": sym("EURUSD"),
            "GBPUSD": sym("GBPUSD"),
            "EURUSD.m": sym("EURUSD.m"),
            "XAUUSD": sym("XAUUSD"),
            "US500": sym("US500"),
        }
        self.symbols["US500"]["name"] = "US500"
        self.tick = {
            "EURUSD": (D("1.08500"), D("1.08510")),
            "GBPUSD": (D("1.27000"), D("1.27020")),
            "EURUSD.m": (D("1.08500"), D("1.08510")),
        }
        self.margin_mode, self.trade_allowed, self.connected = margin_mode, trade_allowed, True
        self.orders: dict[int, dict[str, Any]] = {}  # every order ever, live ones have state PLACED
        self.positions: dict[str, dict[str, Any]] = {}
        self.deals: list[dict[str, Any]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.script: list[Exception | dict[str, Any]] = []  # replies/exceptions for order_send
        self.drop_reply_after_apply = False
        self._tickets = itertools.count(100)
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True

    async def call(self, method: str, **args: Any) -> Any:
        res = await self._call(method, **args)
        return parse_json(json.dumps(res))  # like the real bridge client: decimals, never floats

    async def _call(self, method: str, **args: Any) -> Any:  # noqa: PLR0911, PLR0912
        self.calls.append((method, args))
        if method == "order_send" and self.script:
            item = self.script.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        if not self.connected and method != "terminal_info":
            raise TransientError("terminal is not connected")
        if method == "account_info":
            return {
                "login": 5001,
                "currency": "USD",
                "balance": 10000.5,
                "equity": 10050.25,
                "margin": 100.25,
                "margin_free": 9950.0,
                "margin_mode": self.margin_mode,
                "trade_allowed": self.trade_allowed,
            }
        if method == "terminal_info":
            return {"connected": self.connected, "trade_allowed": True}
        if method == "symbols_get":
            return [{"name": n, "path": v["path"]} for n, v in self.symbols.items()]
        if method == "symbol_info":
            return self.symbols.get(args["symbol"])
        if method == "symbol_info_tick":
            t = self.tick.get(args["symbol"])
            return (
                {"bid": float(t[0]), "ask": float(t[1]), "last": 0.0, "time_msc": NOW_MS}
                if t
                else None
            )
        if method == "positions_get":
            return list(self.positions.values())
        if method == "orders_get":
            return [o for o in self.orders.values() if o["state"] in (a.ST_PLACED, a.ST_PARTIAL)]
        if method == "history_orders_get":
            return list(self.orders.values())
        if method == "history_deals_get":
            return [d for d in self.deals if d["time_msc"] // 1000 >= args["date_from"]]
        if method == "copy_rates_range":
            if args["timeframe"] not in (1, 5, 15, 30, 16385, 16388, 16408, 32769):
                return None
            return [
                {
                    "time": 1_789_000_000 + i * 86400,
                    "open": 1.08 + i / 1000,
                    "high": 1.09 + i / 1000,
                    "low": 1.07 + i / 1000,
                    "close": 1.085 + i / 1000,
                    "tick_volume": 100 + i,
                }
                for i in range(4)
            ]
        if method == "order_send":
            return self._order_send(args["request"])
        raise AssertionError(method)

    # ------------------------------------------------------------------ trading
    def _result(self, code: int, **extra: Any) -> dict[str, Any]:
        return {
            "retcode": code,
            "comment": "Request executed" if code == 10009 else f"code {code}",
            "request_id": 1,
            **extra,
        }

    def _order_send(self, r: dict[str, Any]) -> dict[str, Any]:  # noqa: PLR0911, PLR0912
        act = r["action"]
        if act in (a.ACTION_DEAL, a.ACTION_PENDING):
            info = self.symbols.get(r["symbol"])
            if info is None:
                return self._result(10013)
            vol = D(str(r["volume"]))
            if vol < D("0.01") or vol % D("0.01") != 0:
                return self._result(10014)
            if len(r.get("comment", "")) > a.COMMENT_LIMIT:
                return self._result(10013)
            bid, ask = self.tick[r["symbol"]]
            buy = r["type"] in (a.T_BUY, a.T_BUY_LIMIT, a.T_BUY_STOP, a.T_BUY_STOP_LIMIT)
            if act == a.ACTION_DEAL:
                now_px = ask if buy else bid
                if abs(D(str(r["price"])) - now_px) > r.get("deviation", 0) * POINT:
                    return self._result(10004)  # requote
                if (
                    not (info["filling_mode"] & (1 if r["type_filling"] == a.FILL_FOK else 2))
                    and r["type_filling"] != a.FILL_RETURN
                ):
                    return self._result(10030)
                order = self._new_order(r, a.ST_FILLED, vol, now_px)
                deal = self._deal(order, r["type"], vol, now_px)
                if self.drop_reply_after_apply:
                    self.drop_reply_after_apply = False
                    raise AmbiguousError("reply lost")
                return self._result(
                    10009,
                    order=order["ticket"],
                    deal=deal["ticket"],
                    volume=float(vol),
                    price=float(now_px),
                )
            price = D(str(r["price"]))
            if (r["type"] == a.T_BUY_LIMIT and price >= ask) or (
                r["type"] == a.T_SELL_LIMIT and price <= bid
            ):
                return self._result(10015)  # a limit order must be passive
            order = self._new_order(r, a.ST_PLACED, vol, price)
            if self.drop_reply_after_apply:
                self.drop_reply_after_apply = False
                raise AmbiguousError("reply lost")
            return self._result(10008, order=order["ticket"])
        order = self.orders.get(r.get("order", 0))
        if order is None or order["state"] not in (a.ST_PLACED, a.ST_PARTIAL):
            return self._result(10013)
        if act == a.ACTION_REMOVE:
            order["state"] = a.ST_CANCELED
            return self._result(10009, order=order["ticket"])
        if act == a.ACTION_MODIFY:
            order["price_open"] = float(r["price"])
            if "stoplimit" in r:
                order["price_stoplimit"] = float(r["stoplimit"])
            return self._result(10009, order=order["ticket"])
        return self._result(10013)

    def _new_order(self, r: dict[str, Any], state: int, vol: D, price: D) -> dict[str, Any]:
        t = next(self._tickets)
        o = {
            "ticket": t,
            "symbol": r["symbol"],
            "type": r["type"],
            "state": state,
            "volume_initial": float(vol),
            "volume_current": 0.0 if state == a.ST_FILLED else float(vol),
            "price_open": float(r.get("price", 0)),
            "price_current": float(price),
            "price_stoplimit": float(r.get("stoplimit", 0)),
            "magic": r.get("magic", 0),
            "comment": r.get("comment", ""),
            "time_setup_msc": NOW_MS,
            "type_time": r.get("type_time", 0),
            "type_filling": r.get("type_filling", 2),
            "sl": 0.0,
            "tp": 0.0,
        }
        self.orders[t] = o
        return o

    def _deal(self, order: dict[str, Any], typ: int, vol: D, px: D) -> dict[str, Any]:
        d = {
            "ticket": 9000 + len(self.deals),
            "order": order["ticket"],
            "symbol": order["symbol"],
            "type": typ,
            "entry": 0,
            "volume": float(vol),
            "price": float(px),
            "time_msc": NOW_MS + len(self.deals),
            "magic": order["magic"],
            "comment": order["comment"],
            "commission": 0.0,
            "swap": 0.0,
            "profit": 0.0,
        }
        self.deals.append(d)
        buy = typ == a.T_BUY
        pos = self.positions.get(order["symbol"])
        old = (D(str(pos["volume"])) * (1 if pos["type"] == a.T_BUY else -1)) if pos else D(0)
        new = old + (vol if buy else -vol)
        if new == 0:
            self.positions.pop(order["symbol"], None)
        else:
            self.positions[order["symbol"]] = {
                "ticket": 5000,
                "symbol": order["symbol"],
                "type": a.T_BUY if new > 0 else a.T_SELL,
                "volume": float(abs(new)),
                "price_open": float(px),
                "price_current": float(px),
                "magic": order["magic"],
                "comment": order["comment"],
            }
        return d

    def fill_pending(self, ticket: int, vol: D | None = None) -> None:
        """The market reaches a pending order."""
        o = self.orders[ticket]
        left = D(str(o["volume_current"]))
        take = vol if vol is not None else left
        px = D(str(o["price_open"]))
        self._deal(
            o,
            a.T_BUY if o["type"] in (a.T_BUY_LIMIT, a.T_BUY_STOP, a.T_BUY_STOP_LIMIT) else a.T_SELL,
            take,
            px,
        )
        o["volume_current"] = float(left - take)
        o["state"] = a.ST_FILLED if left - take == 0 else a.ST_PARTIAL
