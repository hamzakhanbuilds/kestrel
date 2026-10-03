"""A stateful fake of the OANDA v20 REST API (practice-like), served through httpx.MockTransport."""

from __future__ import annotations

import itertools
import json
from decimal import Decimal as D
from typing import Any

import httpx

TOKEN, ACCOUNT = "oanda-test-token", "101-001-0000001-001"
STAMP = "2026-10-01T15:00:00.000000000Z"

INSTRUMENTS = [
    {"name": "EUR_USD", "type": "CURRENCY", "pipLocation": -4, "displayPrecision": 5,
     "tradeUnitsPrecision": 0, "minimumTradeSize": "1", "maximumOrderUnits": "100000000", "marginRate": "0.02"},
    {"name": "USD_JPY", "type": "CURRENCY", "pipLocation": -2, "displayPrecision": 3,
     "tradeUnitsPrecision": 0, "minimumTradeSize": "1", "maximumOrderUnits": "100000000", "marginRate": "0.04"},
    {"name": "XAU_USD", "type": "METAL", "pipLocation": -2, "displayPrecision": 3,
     "tradeUnitsPrecision": 0, "minimumTradeSize": "1", "maximumOrderUnits": "5000", "marginRate": "0.05"},
    {"name": "US30_USD", "type": "CFD", "pipLocation": 0, "displayPrecision": 1,
     "tradeUnitsPrecision": 0, "minimumTradeSize": "1", "maximumOrderUnits": "5000", "marginRate": "0.05"},
    {"name": "ZZZ_USD", "type": "CURRENCY", "pipLocation": -4, "displayPrecision": 5,
     "tradeUnitsPrecision": 0, "minimumTradeSize": "1", "maximumOrderUnits": "1000", "marginRate": "0.5"},
]  # fmt: skip


def jr(status: int, body: dict[str, Any]) -> httpx.Response:
    return httpx.Response(status, json=body)


class FakeOanda:
    def __init__(self) -> None:
        self.prices = {
            "EUR_USD": (D("1.08500"), D("1.08510")),
            "USD_JPY": (D("149.500"), D("149.520")),
        }
        self.orders: dict[str, dict[str, Any]] = {}
        self.txs: list[dict[str, Any]] = []
        self.positions: dict[str, dict[str, D]] = {}
        self.calls: list[tuple[str, str]] = []
        self.fail_next: list[httpx.Response | Exception] = []
        self.fail_only: str | None = None
        self.accept_then_drop = False  # create the order, then fail the response
        self._ids = itertools.count(1)
        self.transport = httpx.MockTransport(self.handle)

    def _tid(self) -> str:
        return str(next(self._ids))

    @property
    def last_tid(self) -> str:
        return self.txs[-1]["id"] if self.txs else "1"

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
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            return jr(401, {"errorMessage": "Insufficient authorization to perform request."})
        if request.headers.get("Accept-Datetime-Format") != "RFC3339":
            return jr(400, {"errorMessage": "the adapter must request RFC3339 times"})
        q = dict(request.url.params)
        body = json.loads(request.content) if request.content else {}
        base = f"/v3/accounts/{ACCOUNT}"
        if path.startswith("/v3/instruments/") and path.endswith("/candles"):
            return self._candles(path.split("/")[3], q)
        if not path.startswith(base):
            return jr(404, {"errorMessage": "Invalid value specified for 'accountID'"})
        tail = path[len(base) :]
        if tail == "/summary" and method == "GET":
            return jr(200, {"account": self._summary(), "lastTransactionID": self.last_tid})
        if tail == "/instruments":
            return jr(200, {"instruments": INSTRUMENTS})
        if tail == "/pricing":
            return self._pricing(q)
        if tail == "/openPositions":
            return jr(
                200, {"positions": self._open_positions(), "lastTransactionID": self.last_tid}
            )
        if tail == "/pendingOrders":
            return jr(200, {"orders": [o for o in self.orders.values() if o["state"] == "PENDING"]})
        if tail == "/orders" and method == "POST":
            return self._create(body["order"])
        if tail.startswith("/orders/"):
            return self._order_route(method, tail[len("/orders/") :], body)
        if tail == "/transactions/sinceid":
            after = int(q["id"])
            txs = [t for t in self.txs if int(t["id"]) > after]
            return jr(200, {"transactions": txs, "lastTransactionID": self.last_tid})
        if tail == "/transactions":
            fills = [t for t in self.txs if t["type"] == "ORDER_FILL"]
            return jr(200, {"pages": [f"https://api-fxpractice.oanda.com{base}/transactions/idrange?from=1&to=999"],
                            "count": len(fills), "lastTransactionID": self.last_tid})  # fmt: skip
        if tail == "/transactions/idrange":
            return jr(200, {"transactions": [t for t in self.txs if t["type"] == "ORDER_FILL"],
                            "lastTransactionID": self.last_tid})  # fmt: skip
        if tail.startswith("/transactions/"):
            tid = tail.rsplit("/", 1)[1]
            tx = next((t for t in self.txs if t["id"] == tid), None)
            return (
                jr(200, {"transaction": tx})
                if tx
                else jr(404, {"errorMessage": "no such transaction"})
            )
        return jr(404, {"errorMessage": f"unknown route {method} {tail}"})

    # ------------------------------------------------------------------ state
    def _summary(self) -> dict[str, Any]:
        used = sum(
            (abs(p["units"]) * self.prices[i][0] * D("0.02") for i, p in self.positions.items()),
            D(0),
        )
        return {"id": ACCOUNT, "currency": "USD", "balance": "100000.0000", "NAV": "100050.0000",
                "marginUsed": f"{used:.4f}", "marginAvailable": f"{D('100050') - used:.4f}",
                "marginCloseoutPercent": "0.00000", "openTradeCount": len(self.positions)}  # fmt: skip

    def _open_positions(self) -> list[dict[str, Any]]:
        out = []
        for inst, p in self.positions.items():
            if p["units"] == 0:
                continue
            side = {
                "units": str(p["units"]),
                "averagePrice": str(p["avg"]),
                "unrealizedPL": "0.0000",
            }
            empty = {"units": "0", "unrealizedPL": "0.0000"}
            out.append({"instrument": inst, "long": side if p["units"] > 0 else empty,
                        "short": side if p["units"] < 0 else empty})  # fmt: skip
        return out

    def _pricing(self, q: dict[str, str]) -> httpx.Response:
        prices = []
        for name in q["instruments"].split(","):
            if name in self.prices:
                bid, ask = self.prices[name]
                prices.append({"instrument": name, "time": STAMP, "tradeable": True, "status": "tradeable",
                               "bids": [{"price": str(bid), "liquidity": 10000000}],
                               "asks": [{"price": str(ask), "liquidity": 10000000}]})  # fmt: skip
        return jr(200, {"prices": prices})

    def _candles(self, name: str, q: dict[str, str]) -> httpx.Response:
        if name not in self.prices:
            return jr(400, {"errorMessage": "Invalid value specified for 'instrument'"})
        rows = []
        for day in range(1, 6):
            rows.append({"time": f"2026-09-{20 + day:02d}T21:00:00.000000000Z", "complete": True, "volume": 1000 + day,
                         "mid": {"o": "1.08000", "h": "1.09000", "l": "1.07000", "c": "1.08500"}})  # fmt: skip
        rows.append({"time": "2026-10-01T21:00:00.000000000Z", "complete": False, "volume": 5,
                     "mid": {"o": "1.08", "h": "1.09", "l": "1.07", "c": "1.085"}})  # fmt: skip
        return jr(200, {"instrument": name, "granularity": q.get("granularity"), "candles": rows})

    def _reject(self, order: dict[str, Any], reason: str) -> httpx.Response:
        tx = {"id": self._tid(), "type": f"{order['type']}_ORDER_REJECT", "rejectReason": reason}
        return jr(400, {"orderRejectTransaction": tx, "errorMessage": f"Order rejected: {reason}",
                        "lastTransactionID": tx["id"]})  # fmt: skip

    def _create(self, o: dict[str, Any]) -> httpx.Response:
        name = o["instrument"]
        if name not in self.prices:
            return self._reject(o, "INSTRUMENT_NOT_TRADEABLE")
        cid = (o.get("clientExtensions") or {}).get("id")
        if cid and any(
            (x.get("clientExtensions") or {}).get("id") == cid for x in self.orders.values()
        ):
            return self._reject(o, "CLIENT_ORDER_ID_ALREADY_EXISTS")
        units = D(o["units"])
        if o["type"] == "MARKET" and o["timeInForce"] not in ("FOK", "IOC"):
            return self._reject(o, "TIME_IN_FORCE_INVALID")
        if o.get("positionFill") == "REDUCE_ONLY":
            held = self.positions.get(name, {"units": D(0)})["units"]
            if held == 0 or (held > 0) == (units > 0):
                return self._reject(o, "POSITION_CLOSEOUT_FAILED")
        oid = self._tid()
        order = {"id": oid, "createTime": STAMP, "state": "PENDING", "type": o["type"], "instrument": name,
                 "units": o["units"], "timeInForce": o["timeInForce"], "positionFill": o.get("positionFill", "DEFAULT"),
                 "clientExtensions": o.get("clientExtensions")}  # fmt: skip
        if "price" in o:
            order["price"] = o["price"]
        self.orders[oid] = order
        self.txs.append({"id": oid, "type": f"{o['type']}_ORDER", "instrument": name})
        result: dict[str, Any] = {
            "orderCreateTransaction": {"id": oid, "type": f"{o['type']}_ORDER"}
        }
        bid, ask = self.prices[name]
        px = ask if units > 0 else bid
        marketable = o["type"] == "MARKET" or (
            o["type"] == "LIMIT"
            and ((units > 0 and D(o["price"]) >= ask) or (units < 0 and D(o["price"]) <= bid))
        )
        if marketable:
            result["orderFillTransaction"] = self._fill(order, units, px)
        result["lastTransactionID"] = self.last_tid
        if self.accept_then_drop:
            self.accept_then_drop = False
            raise httpx.ReadTimeout("response lost")
        return jr(201, result)

    def _fill(self, order: dict[str, Any], units: D, price: D) -> dict[str, Any]:
        fid = self._tid()
        tx = {"id": fid, "type": "ORDER_FILL", "orderID": order["id"], "instrument": order["instrument"],
              "units": str(units), "price": str(price), "time": STAMP, "commission": "0.0000",
              "accountCurrency": "USD"}  # fmt: skip
        self.txs.append(tx)
        order["state"], order["fillingTransactionID"], order["filledTime"] = "FILLED", fid, STAMP
        pos = self.positions.setdefault(order["instrument"], {"units": D(0), "avg": price})
        new = pos["units"] + units
        if pos["units"] == 0 or (pos["units"] > 0) == (units > 0):
            total = abs(pos["units"]) + abs(units)
            pos["avg"] = (pos["avg"] * abs(pos["units"]) + price * abs(units)) / total
        pos["units"] = new
        return tx

    def _order_route(self, method: str, spec: str, body: dict[str, Any]) -> httpx.Response:
        cancel = spec.endswith("/cancel")
        spec = spec.removesuffix("/cancel")
        if spec.startswith("@"):
            order = next((o for o in self.orders.values()
                          if (o.get("clientExtensions") or {}).get("id") == spec[1:]), None)  # fmt: skip
        else:
            order = self.orders.get(spec)
        if order is None:
            return jr(404, {"errorMessage": "The Order specified does not exist"})
        if method == "GET":
            return jr(200, {"order": order, "lastTransactionID": self.last_tid})
        if order["state"] != "PENDING":
            return self._reject(order, "ORDER_DOES_NOT_EXIST")
        if cancel:
            order["state"], order["cancelledTime"] = "CANCELLED", STAMP
            tx = {
                "id": self._tid(),
                "type": "ORDER_CANCEL",
                "orderID": order["id"],
                "reason": "CLIENT_REQUEST",
            }
            self.txs.append(tx)
            return jr(200, {"orderCancelTransaction": tx, "lastTransactionID": tx["id"]})
        new = dict(body["order"])  # replace: cancel + create, no client extensions carried over
        order["state"], order["cancelledTime"] = "CANCELLED", STAMP
        new_id = self._tid()
        order["replacedByOrderID"] = new_id
        created = {"id": new_id, "createTime": STAMP, "state": "PENDING", "replacesOrderID": order["id"],
                   "clientExtensions": None, **new}  # fmt: skip
        self.orders[new_id] = created
        tx = {
            "id": self._tid(),
            "type": "ORDER_CANCEL",
            "orderID": order["id"],
            "reason": "CLIENT_REQUEST_REPLACED",
        }
        self.txs.append(tx)
        return jr(201, {"orderCancelTransaction": tx, "orderCreateTransaction": {"id": new_id},
                        "lastTransactionID": self.last_tid})  # fmt: skip
