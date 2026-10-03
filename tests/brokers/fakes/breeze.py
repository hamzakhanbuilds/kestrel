"""A stateful fake of the ICICI Breeze API (documented parts) and its SecurityMaster.zip (columns UNVERIFIED)."""

from __future__ import annotations

import hashlib
import io
import itertools
import json
import zipfile
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from typing import Any
from zoneinfo import ZoneInfo

import httpx

APP_KEY, SECRET, SESSION = "breeze-app-key", "breeze-secret", "breeze-session-token"
STOCK = "RELIND"  # ICICI's short code for RELIANCE

CM_FILE = (
    '"Token","ShortName","Series","CompanyName","TickSize","Lotsize","ExchangeCode"\n'
    '"2885","RELIND","EQ","RELIANCE INDUSTRIES","0.05","1","RELIANCE"\n'
    '"11536","TCS","EQ","TCS","0.05","1","TCS"\n'
    '"9999","RELIND","BE","RELIANCE INDUSTRIES","0.05","1","RELIANCE"\n'
    '"9998","BADLOT","EQ","BAD","0.05","0","BADLOT"\n'
)
FO_FILE = (
    '"Token","InstrumentName","ShortName","Series","ExpiryDate","StrikePrice","OptionType","LotSize","TickSize"\n'
    '"35003","FUTIDX","NIFTY","XX","27-Oct-2026","0","XX","75","0.05"\n'
    '"35004","OPTIDX","NIFTY","XX","27-Oct-2026","25000","CE","75","0.05"\n'
)


def master_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("NSEScripMaster.txt", CM_FILE)
        z.writestr("FONSEScripMaster.txt", FO_FILE)
        z.writestr("BSEScripMaster.txt", "ignored")
    return buf.getvalue()


def ok(data: Any) -> httpx.Response:
    return httpx.Response(200, json={"Success": data, "Status": 200, "Error": None})


def fail(message: str, status: int = 500) -> httpx.Response:
    return httpx.Response(200, json={"Success": None, "Status": status, "Error": message})


_IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 10, 1, 14, 0, tzinfo=UTC)  # 19:30 IST (same as the tests)


class FakeBreeze:
    def __init__(self) -> None:
        self.history_requests: list[dict[str, Any]] = []
        self.daily_closes = [
            ((NOW - timedelta(days=d)).date(), D(2500) + d) for d in range(40, 0, -1)
        ]
        self.quote = (D("2499.90"), D("2500.00"))
        self.orders: dict[str, dict[str, Any]] = {}
        self.positions: dict[str, dict[str, D]] = {}
        self.calls: list[tuple[str, str]] = []
        self.bodies: list[dict[str, Any]] = []
        self.fail_next: list[httpx.Response | Exception] = []
        self.fail_only: str | None = None
        self.accept_then_drop = False
        self.master_status = 200
        self.bad_checksums = 0
        self._ids = itertools.count(1)
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:  # noqa: PLR0911, PLR0912
        method, path = request.method, request.url.path
        self.calls.append((method, path))
        if request.url.host == "directlink.icicidirect.com":
            return httpx.Response(
                self.master_status, content=master_zip() if self.master_status == 200 else b""
            )
        if self.fail_next and (
            self.fail_only is None or f"{method} {path}".startswith(self.fail_only)
        ):
            scripted = self.fail_next.pop(0)
            if isinstance(scripted, Exception):
                raise scripted
            return scripted
        body_text = request.content.decode() if request.content else ""
        stamp = request.headers.get("X-Timestamp", "")
        expected = "token " + hashlib.sha256((stamp + body_text + SECRET).encode()).hexdigest()
        if (
            request.headers.get("X-Checksum") != expected
            or request.headers.get("X-AppKey") != APP_KEY
        ):
            self.bad_checksums += 1
            return fail("Invalid checksum", 401)
        if request.headers.get("X-SessionToken") != SESSION:
            return fail("Session token is invalid or expired", 401)
        body = json.loads(body_text) if body_text else {}
        self.bodies.append(body)
        p = path.removeprefix("/breezeapi/api/v1")
        if p == "/funds":
            return ok(
                {
                    "total_bank_balance": 100000.75,
                    "allocated_equity": 80000,
                    "block_by_trade_equity": 10000.25,
                    "block_by_trade_balance": 10000.25,
                    "unallocated_balance": "20000.75",
                }
            )
        if p == "/portfoliopositions":
            return ok(
                [
                    {
                        "exchange_code": "NSE",
                        "stock_code": STOCK,
                        "product_type": "cash",
                        "expiry_date": None,
                        "right": "Others",
                        "strike_price": "0",
                        "action": "Buy" if pos["qty"] > 0 else "Sell",
                        "quantity": str(abs(int(pos["qty"]))),
                        "average_price": str(pos["avg"]),
                        "ltp": str(pos["avg"]),
                    }
                    for pos in self.positions.values()
                    if pos["qty"] != 0
                ]
            )
        if p == "/order" and method == "GET":
            return ok(
                [
                    self._row(o)
                    for o in self.orders.values()
                    if o["exchange_code"] == body["exchange_code"]
                ]
            )
        if p == "/order" and method == "POST":
            return self._place(body)
        if p == "/order" and method == "PUT":
            return self._modify(body)
        if p == "/order" and method == "DELETE":
            return self._cancel(body["order_id"])
        if p == "/quotes":
            bid, ask = self.quote
            return ok(
                [
                    {
                        "exchange_code": body["exchange_code"],
                        "stock_code": body["stock_code"],
                        "ltp": str(ask),
                        "best_bid_price": str(bid),
                        "best_bid_quantity": "100",
                        "best_offer_price": str(ask),
                        "best_offer_quantity": "200",
                    }
                ]
            )
        if p == "/historicalcharts":
            self.history_requests.append(body)
            lo = datetime.fromisoformat(body["from_date"].replace("Z", "+00:00"))
            hi = datetime.fromisoformat(body["to_date"].replace("Z", "+00:00"))
            rows = []
            for day, close in self.daily_closes:
                local = datetime.combine(day, datetime.min.time())  # documented shape: local time
                as_utc = local.replace(tzinfo=_IST).astimezone(UTC)
                if lo <= as_utc < hi:
                    rows.append({
                        "datetime": local.strftime("%Y-%m-%d %H:%M:%S"), "stock_code": body["stock_code"],
                        "exchange_code": body["exchange_code"], "product_type": None, "open": str(close - 2),
                        "high": str(close + 3), "low": str(close - 5), "close": str(close), "volume": "1951",
                        "open_interest": None, "count": 7,
                    })  # fmt: skip
            return ok(rows)
        return httpx.Response(404, json={"Status": 404, "Error": "no route", "Success": None})

    @staticmethod
    def _row(o: dict[str, Any]) -> dict[str, Any]:
        return {k: str(v) if isinstance(v, D) else v for k, v in o.items() if not k.startswith("_")}

    def _place(self, b: dict[str, Any]) -> httpx.Response:
        if b["order_type"] not in ("limit", "stoploss"):
            return fail("Market orders are not allowed")
        if b["stock_code"] != STOCK:
            return fail("Invalid stock code")
        if " " in b["user_remark"]:
            return fail("user_remark must not contain spaces")
        oid = f"2026100100{next(self._ids):06d}"
        qty = int(b["quantity"])
        order = {
            "order_id": oid,
            "exchange_order_id": f"E{oid}",
            "exchange_code": b["exchange_code"],
            "stock_code": b["stock_code"],
            "product_type": b["product"].capitalize(),
            "action": b["action"].capitalize(),
            "order_type": b["order_type"].capitalize(),
            "stoploss": b["stoploss"],
            "quantity": str(qty),
            "price": D(b["price"]),
            "validity": b["validity"].capitalize(),
            "expiry_date": "",
            "right": "Others",
            "strike_price": "0",
            "average_price": D(0),
            "cancelled_quantity": "0",
            "pending_quantity": str(qty),
            "status": "Ordered",
            "user_remark": b["user_remark"],
            "order_datetime": "01-Oct-2026 20:30:00",
            "_bag": b,
        }
        self.orders[oid] = order
        self._match(order)
        if self.accept_then_drop:
            self.accept_then_drop = False
            raise httpx.ReadTimeout("response lost")
        return ok(
            {
                "order_id": oid,
                "message": "Your Order has been placed successfully.",
                "user_remark": b["user_remark"],
            }
        )

    def _apply_fill(self, o: dict[str, Any], qty: int, px: D) -> None:
        total = int(o["quantity"]) - int(o["pending_quantity"])
        prior_cost = D(o["average_price"]) * total
        o["pending_quantity"] = str(int(o["pending_quantity"]) - qty)
        o["average_price"] = (prior_cost + px * qty) / (total + qty)
        o["status"] = "Executed" if int(o["pending_quantity"]) == 0 else "Partially Executed"
        buy = o["action"] == "Buy"
        pos = self.positions.setdefault("p", {"qty": D(0), "avg": px})
        pos["qty"] += qty if buy else -qty
        pos["avg"] = px

    def partial_fill(self, oid: str, qty: int, px: D) -> None:
        self._apply_fill(self.orders[oid], qty, px)

    def _match(self, o: dict[str, Any]) -> None:
        bid, ask = self.quote
        buy = o["action"] == "Buy"
        marketable = o["order_type"] == "Limit" and (
            o["price"] >= ask if buy else o["price"] <= bid
        )
        if marketable and o["status"] == "Ordered":
            self._apply_fill(o, int(o["pending_quantity"]), ask if buy else bid)

    def _modify(self, b: dict[str, Any]) -> httpx.Response:
        o = self.orders.get(b["order_id"])
        if o is None or o["status"] not in ("Ordered", "Partially Executed"):
            return fail("order cannot be modified")
        o["price"], o["stoploss"] = D(b["price"]), b["stoploss"]
        self._match(o)
        return ok({"order_id": o["order_id"], "message": "modified"})

    def _cancel(self, oid: str) -> httpx.Response:
        o = self.orders.get(oid)
        if o is None or o["status"] != "Ordered":
            return fail("order cannot be cancelled")
        o["status"], o["cancelled_quantity"], o["pending_quantity"] = (
            "Cancelled",
            o["pending_quantity"],
            "0",
        )
        return ok({"order_id": oid, "message": "cancelled"})
