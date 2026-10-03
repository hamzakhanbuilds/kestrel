"""A stateful fake of a cTrader Open API session (documented messages; enum numbers and payload numbers partly UNVERIFIED)."""

from __future__ import annotations

import asyncio
import itertools
import json
from collections.abc import AsyncIterator
from decimal import Decimal as D
from typing import Any

from bot.brokers.base import AmbiguousError, TransientError
from bot.brokers.ctrader import adapter as a
from bot.core.dataio import parse_json

CLIENT_ID, SECRET, TOKEN, CTID = "client-id", "client-secret", "ctrader-token", 4242
EURUSD, GBPUSD = 1, 2
NOW_MS = 1_790_000_000_000


class FakeCtraderConnection:
    def __init__(self, *, account_type: int | None = 1) -> None:
        self.connected = False
        self.account_type = account_type
        self.bid_ask = {EURUSD: (D("1.08500"), D("1.08510")), GBPUSD: (D("1.27000"), D("1.27020"))}
        self.orders: dict[int, dict[str, Any]] = {}
        self.positions: dict[int, dict[str, Any]] = {}
        self.deals: list[dict[str, Any]] = []
        self.requests: list[tuple[int, dict[str, Any]]] = []
        self.script: list[Exception | tuple[int, dict[str, Any]]] = []
        self.drop_reply_after_apply = False
        self._ids = itertools.count(1)
        self._events: asyncio.Queue[tuple[int, dict[str, Any]]] = asyncio.Queue()

    async def connect(self) -> None:
        self.connected = True

    async def close(self) -> None:
        self.connected = False

    async def events(self) -> AsyncIterator[tuple[int, dict[str, Any]]]:
        while self.connected:
            try:
                yield await asyncio.wait_for(self._events.get(), 0.05)
            except TimeoutError:
                continue

    def push_spot(self, sid: int, bid: D | None, ask: D | None) -> None:
        body: dict[str, Any] = {"ctidTraderAccountId": CTID, "symbolId": sid, "timestamp": NOW_MS}
        if bid is not None:
            body["bid"] = int(bid * 100_000)
        if ask is not None:
            body["ask"] = int(ask * 100_000)
        self._events.put_nowait((a.SPOT_EVENT, body))

    async def request(
        self, payload_type: int, payload: dict[str, Any], *, mutating: bool = False
    ) -> tuple[int, dict[str, Any]]:
        ptype, body = await self._handle(payload_type, payload, mutating)
        return ptype, parse_json(
            json.dumps(body)
        )  # like the real transport: decimals, never floats

    async def _handle(  # noqa: PLR0911, PLR0912
        self, payload_type: int, payload: dict[str, Any], mutating: bool
    ) -> tuple[int, dict[str, Any]]:
        if not self.connected:
            raise TransientError("not connected")
        self.requests.append((payload_type, payload))
        if self.script:
            item = self.script.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        t = payload_type
        if t == a.APP_AUTH:
            if payload["clientId"] != CLIENT_ID or payload["clientSecret"] != SECRET:
                return a.ERROR_RES, {
                    "errorCode": "CH_CLIENT_AUTH_FAILURE",
                    "description": "bad client",
                }
            return 2101, {}
        if t == a.ACCOUNT_AUTH:
            if payload["accessToken"] != TOKEN:
                return a.ERROR_RES, {
                    "errorCode": "CH_ACCESS_TOKEN_INVALID",
                    "description": "bad token",
                }
            return 2103, {"ctidTraderAccountId": CTID}
        if payload.get("ctidTraderAccountId") != CTID:
            return a.ERROR_RES, {"errorCode": "CH_CTID_TRADER_ACCOUNT_NOT_FOUND"}
        if t == a.TRADER:
            trader: dict[str, Any] = {"balance": 10000050, "moneyDigits": 2}
            if self.account_type is not None:
                trader["accountType"] = self.account_type
            return 2122, {"trader": trader}
        if t == a.SYMBOLS_LIST:
            return 2115, {
                "symbol": [
                    {"symbolId": EURUSD, "symbolName": "EURUSD", "enabled": True},
                    {"symbolId": GBPUSD, "symbolName": "GBPUSD", "enabled": True},
                    {"symbolId": 9, "symbolName": "US500", "enabled": True},
                    {"symbolId": 8, "symbolName": "USDJPY", "enabled": False},
                ]
            }
        if t == a.SYMBOL_BY_ID:
            return 2117, {
                "symbol": [
                    {
                        "symbolId": i,
                        "digits": 5,
                        "pipPosition": 4,
                        "lotSize": 10_000_000,
                        "minVolume": 100_000,
                        "stepVolume": 100_000,
                        "maxVolume": 100_000_000_00,
                    }
                    for i in payload["symbolId"]
                ]
            }
        if t == a.RECONCILE:
            return 2125, {
                "position": list(self.positions.values()),
                "order": [o for o in self.orders.values() if o["orderStatus"] == a.ST_ACCEPTED],
            }
        if t == a.ORDER_LIST:
            return 2176, {"order": list(self.orders.values()), "hasMore": False}
        if t == a.DEAL_LIST:
            return 2134, {
                "deal": [
                    d for d in self.deals if d["executionTimestamp"] >= payload["fromTimestamp"]
                ],
                "hasMore": False,
            }
        if t == a.SUBSCRIBE_SPOTS:
            return 2128, {}
        if t == a.TRENDBARS:
            if payload["period"] not in (1, 5, 7, 8, 9, 10, 12, 13):
                return a.ERROR_RES, {"errorCode": "INVALID_REQUEST", "description": "bad period"}
            return 2138, {
                "trendbar": [
                    {
                        "low": 108_000 + i * 10,
                        "deltaOpen": 20,
                        "deltaHigh": 50,
                        "deltaClose": 30,
                        "volume": 100 + i,
                        "utcTimestampInMinutes": 29_800_000 + i * 1440,
                    }
                    for i in range(4)
                ]
            }
        if t == a.NEW_ORDER:
            return self._new(payload, mutating)
        if t == a.AMEND_ORDER:
            return self._amend(payload)
        if t == a.CANCEL_ORDER:
            return self._cancel(payload["orderId"])
        return a.ERROR_RES, {"errorCode": "INVALID_REQUEST", "description": f"unknown payload {t}"}

    # ------------------------------------------------------------------ trading
    def _event(self, etype: int, order: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return a.EXECUTION_EVENT, {
            "ctidTraderAccountId": CTID,
            "executionType": etype,
            "order": dict(order),
        }

    def _new(self, p: dict[str, Any], mutating: bool) -> tuple[int, dict[str, Any]]:
        if p["symbolId"] not in self.bid_ask:
            return a.ORDER_ERROR_EVENT, {
                "errorCode": "SYMBOL_NOT_FOUND",
                "description": "unknown symbol",
            }
        if p["volume"] % 100_000 != 0:
            return a.ORDER_ERROR_EVENT, {
                "errorCode": "TRADING_BAD_VOLUME",
                "description": "volume step",
            }
        oid = next(self._ids) + 7000
        order = {
            "orderId": oid,
            "tradeData": {
                "symbolId": p["symbolId"],
                "volume": p["volume"],
                "tradeSide": p["tradeSide"],
                "openTimestamp": NOW_MS,
                "label": p.get("label"),
            },
            "orderType": p["orderType"],
            "orderStatus": a.ST_ACCEPTED,
            "clientOrderId": p.get("clientOrderId"),
            "executedVolume": 0,
            "limitPrice": p.get("limitPrice"),
            "stopPrice": p.get("stopPrice"),
            "timeInForce": p.get("timeInForce", 2),
            "utcLastUpdateTimestamp": NOW_MS,
        }
        self.orders[oid] = order
        self._match(order)
        if self.drop_reply_after_apply and mutating:
            self.drop_reply_after_apply = False
            raise AmbiguousError("reply lost")
        return self._event(3 if order["orderStatus"] == a.ST_FILLED else 2, order)

    def _match(self, o: dict[str, Any]) -> None:
        bid, ask = self.bid_ask[o["tradeData"]["symbolId"]]
        buy = o["tradeData"]["tradeSide"] == a.BUY
        limit = D(str(o["limitPrice"])) if o.get("limitPrice") is not None else None
        marketable = o["orderType"] == 1 or (
            o["orderType"] == 2 and limit is not None and (limit >= ask if buy else limit <= bid)
        )
        if marketable and o["orderStatus"] == a.ST_ACCEPTED:
            self.fill(
                o["orderId"],
                D(o["tradeData"]["volume"]) - D(o["executedVolume"]),
                ask if buy else bid,
            )

    def fill(self, oid: int, volume: D, px: D) -> None:
        o = self.orders[oid]
        sid, side = o["tradeData"]["symbolId"], o["tradeData"]["tradeSide"]
        o["executedVolume"] = int(D(o["executedVolume"]) + volume)
        o["executionPrice"] = float(px)
        done = o["executedVolume"] >= o["tradeData"]["volume"]
        if done:
            o["orderStatus"] = a.ST_FILLED
        self.deals.append(
            {
                "dealId": 9000 + len(self.deals),
                "orderId": oid,
                "positionId": 1,
                "volume": o["tradeData"]["volume"],
                "filledVolume": int(volume),
                "symbolId": sid,
                "createTimestamp": NOW_MS,
                "executionTimestamp": NOW_MS + len(self.deals),
                "executionPrice": float(px),
                "tradeSide": side,
                "dealStatus": 2 if done else 3,
            }
        )
        self._apply_position(sid, side, int(volume), px)

    def _apply_position(self, sid: int, side: int, volume: int, px: D) -> None:
        signed = volume if side == a.BUY else -volume
        pos = self.positions.get(sid)
        old = (
            (pos["tradeData"]["volume"] * (1 if pos["tradeData"]["tradeSide"] == a.BUY else -1))
            if pos
            else 0
        )
        new = old + signed
        if new == 0:
            self.positions.pop(sid, None)
            return
        self.positions[sid] = {
            "positionId": 1,
            "tradeData": {
                "symbolId": sid,
                "volume": abs(new),
                "tradeSide": a.BUY if new > 0 else a.SELL,
            },
            "price": float(px),
            "positionStatus": 1,
        }

    def _amend(self, p: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        o = self.orders.get(p["orderId"])
        if o is None or o["orderStatus"] != a.ST_ACCEPTED:
            return a.ORDER_ERROR_EVENT, {
                "errorCode": "ORDER_NOT_FOUND",
                "description": "not pending",
                "orderId": p["orderId"],
            }
        for k in ("limitPrice", "stopPrice"):
            if k in p:
                o[k] = p[k]
        if "volume" in p:
            o["tradeData"]["volume"] = p["volume"]
        self._match(o)
        return self._event(4, o)

    def _cancel(self, oid: int) -> tuple[int, dict[str, Any]]:
        o = self.orders.get(oid)
        if o is None or o["orderStatus"] != a.ST_ACCEPTED:
            return a.ORDER_ERROR_EVENT, {
                "errorCode": "ORDER_NOT_FOUND",
                "description": "not pending",
                "orderId": oid,
            }
        o["orderStatus"] = a.ST_CANCELLED
        return self._event(5, o)
