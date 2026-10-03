"""A stateful fake of the Kotak Neo Trade API (documented paths/fields; some response rows UNVERIFIED)."""

from __future__ import annotations

import itertools
import json
from datetime import UTC, datetime
from decimal import Decimal as D
from typing import Any
from urllib.parse import parse_qs

import httpx

BASE = "https://cis.test.kotak"
CONSUMER, TRADE_TOKEN, SID = "consumer-key", "trade-token", "sid-123"
RELIANCE_TOK, TCS_TOK, FUT_TOK = "2885", "11536", "35003"
EXPIRY_EPOCH = int(datetime(2026, 10, 27, 9, 0, tzinfo=UTC).timestamp()) - 315511200
NOW_TEXT = "01-Oct-2026 19:30:00"  # IST wall clock of the tests' fixed clock (14:00 UTC)

CM_CSV = (
    "pSymbol,pGroup,pExchSeg,pTrdSymbol,pSymbolName,pInstType,lLotSize,dTickSize\n"
    "2885,EQ,nse_cm,RELIANCE-EQ,RELIANCE,,1,5\n"
    "11536,EQ,nse_cm,TCS-EQ,TCS,,1,5\n"
    "7777,BE,nse_cm,RELIANCE-BE,RELIANCE,,1,5\n"
    "6666,EQ,nse_cm,BADLOT-EQ,BADLOT,,0,5\n"
)
FO_CSV = (
    "pSymbol,pExchSeg,pTrdSymbol,pSymbolName,pInstType,pOptionType,lLotSize,dTickSize,lExpiryDate,dStrikePrice;\n"
    f"35003,nse_fo,NIFTY26OCTFUT,NIFTY,FUTIDX,XX,75,5,{EXPIRY_EPOCH},-1\n"
    f"35004,nse_fo,NIFTY26OCT25000CE,NIFTY,OPTIDX,CE,75,5,{EXPIRY_EPOCH},2500000\n"
)


def jr(body: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=body)


def ok(**kw: Any) -> httpx.Response:
    return jr({"stat": "Ok", "stCode": 200, **kw})


def not_ok(message: str, code: int = 1004) -> httpx.Response:
    return jr({"stat": "Not_Ok", "emsg": message, "stCode": code})


class FakeKotak:
    def __init__(self) -> None:
        self.quotes = {
            RELIANCE_TOK: (D("2499.90"), D("2500.00")),
            TCS_TOK: (D("3999.90"), D("4000.00")),
        }
        self.symbols = {RELIANCE_TOK: "RELIANCE-EQ", TCS_TOK: "TCS-EQ"}
        self.orders: dict[str, dict[str, Any]] = {}
        self.trades: list[dict[str, Any]] = []
        self.positions: dict[str, dict[str, D]] = {}
        self.calls: list[tuple[str, str]] = []
        self.bodies: list[dict[str, Any]] = []
        self.fail_next: list[httpx.Response | Exception] = []
        self.fail_only: str | None = None
        self.accept_then_drop = False
        self.master_status = 200
        self._ids = itertools.count(1)
        self.transport = httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:  # noqa: PLR0911, PLR0912
        method, path, host = request.method, request.url.path, request.url.host
        self.calls.append((method, path))
        if host == "files.test.kotak":
            if self.master_status != 200:
                return httpx.Response(self.master_status)
            return httpx.Response(
                200,
                text={"nse_cm-v1.csv": CM_CSV, "nse_fo.csv": FO_CSV}.get(
                    path.rsplit("/", 1)[-1], ""
                ),
            )
        if self.fail_next and (
            self.fail_only is None or f"{method} {path}".startswith(self.fail_only)
        ):
            scripted = self.fail_next.pop(0)
            if isinstance(scripted, Exception):
                raise scripted
            return scripted
        if path.startswith(("/script-details", "/market-data")):
            if request.headers.get("Authorization") != CONSUMER:
                return httpx.Response(401, json={"message": "invalid token"})
            return self._market(path, dict(request.url.params))
        h = request.headers
        if (
            h.get("Auth") != TRADE_TOKEN
            or h.get("Sid") != SID
            or h.get("neo-fin-key") != "neotradeapi"
        ):
            return httpx.Response(
                401, json={"stat": "Not_Ok", "emsg": "Invalid session token", "stCode": 401}
            )
        body: dict[str, Any] = {}
        if request.content:
            form = parse_qs(request.content.decode())
            body = json.loads(form["jData"][0])
            self.bodies.append(body)
        if path == "/quick/user/limits":
            return ok(
                Net="100000.75", MarginUsed="10000.25", NotionalCash="90000.50", CollateralValue="0"
            )
        if path == "/quick/user/positions":
            return ok(
                data=[
                    {
                        "prod": "CNC",
                        "exSeg": "nse_cm",
                        "trdSym": self.symbols[t],
                        "flBuyQty": str(int(max(p["qty"], 0))),
                        "flSellQty": str(int(max(-p["qty"], 0))),
                        "cfBuyQty": "0",
                        "cfSellQty": "0",
                        "buyAmt": str(max(p["qty"], 0) * p["avg"]),
                        "sellAmt": str(max(-p["qty"], 0) * p["avg"]),
                        "cfBuyAmt": "0",
                        "cfSellAmt": "0",
                    }
                    for t, p in self.positions.items()
                    if p["qty"] != 0
                ]
            )
        if path == "/quick/user/orders":
            return ok(data=[self._row(o) for o in self.orders.values()])
        if path == "/quick/user/trades":
            return ok(data=self.trades)
        if path == "/quick/order/rule/ms/place":
            return self._place(body)
        if path == "/quick/order/vr/modify":
            return self._modify(body)
        if path == "/quick/order/cancel":
            return self._cancel(body["on"])
        return httpx.Response(404, json={"stat": "Not_Ok", "emsg": f"no route {path}"})

    def _market(self, path: str, q: dict[str, str]) -> httpx.Response:
        if path.endswith("/masterscrip/file-paths"):
            return jr(
                {
                    "data": {
                        "filesPaths": [
                            "https://files.test.kotak/nse_cm-v1.csv",
                            "https://files.test.kotak/nse_fo.csv",
                            "https://files.test.kotak/bse_cm-v1.csv",
                            "https://files.test.kotak/mcx_fo.csv",
                        ]
                    }
                }
            )
        if "/quotes/neosymbol/" in path:
            rows = []
            for item in path.split("/neosymbol/")[1].split("/", maxsplit=1)[0].split(","):
                seg, tok = item.split("|")
                if tok in self.quotes:
                    bid, ask = self.quotes[tok]
                    rows.append(
                        {
                            "exchange_token": tok,
                            "exchange": seg,
                            "ltp": str(ask),
                            "depth": {
                                "buy": [{"price": str(bid), "quantity": 100, "orders": 2}],
                                "sell": [{"price": str(ask), "quantity": 200, "orders": 3}],
                            },
                        }
                    )
            return jr(rows)
        if path == "/market-data/1.0/historical/details":
            if q["interval"] not in ("1min", "5min", "15min", "30min", "60min", "D"):
                return jr(
                    {"status": "ERROR", "fault": {"code": 400, "message": "bad interval"}}, 400
                )
            candles = [
                [
                    f"2026-09-{20 + i:02d}T09:15:00+0530",
                    2490 + i,
                    2510 + i,
                    2480 + i,
                    2500 + i,
                    1000 + i,
                    0,
                ]
                for i in range(1, 5)
            ]
            return jr(
                {"status": "success", "interval": q["interval"], "data": {"candles": candles}}
            )
        return httpx.Response(404)

    @staticmethod
    def _row(o: dict[str, Any]) -> dict[str, Any]:
        return {k: str(v) if isinstance(v, D) else v for k, v in o.items() if not k.startswith("_")}

    def _place(self, b: dict[str, Any]) -> httpx.Response:
        tok = next((t for t, s in self.symbols.items() if s == b["ts"]), None)
        if tok is None:
            return not_ok("Invalid trading symbol", 1004)
        no = f"2610010000{next(self._ids):05d}"
        order = {
            "nOrdNo": no,
            "ordSt": "open",
            "trdSym": b["ts"],
            "qty": b["qt"],
            "fldQty": "0",
            "prc": D(b["pr"]),
            "avgPrc": D(0),
            "trnsTp": b["tt"],
            "prcTp": b["pt"],
            "exSeg": b["es"],
            "ordDtTm": NOW_TEXT,
            "vldt": b["rt"],
            "prod": b["pc"],
            "trgPrc": D(b["tp"]),
            "rejRsn": "",
            "_tok": tok,
            "_bag": b,
        }
        self.orders[no] = order
        self._match(order)
        if self.accept_then_drop:
            self.accept_then_drop = False
            raise httpx.ReadTimeout("response lost")
        return ok(nOrdNo=no)

    def inject_order(self, b: dict[str, Any]) -> None:
        """An order that exists at the broker although the response was lost (same shape as _place)."""
        self._place(b)

    def _match(self, o: dict[str, Any]) -> None:
        bid, ask = self.quotes[o["_tok"]]
        buy = o["trnsTp"] == "B"
        marketable = o["prcTp"] == "MKT" or (
            o["prcTp"] == "L" and (o["prc"] >= ask if buy else o["prc"] <= bid)
        )
        if marketable and o["ordSt"] == "open":
            px, qty = (ask if buy else bid), int(o["qty"])
            o.update(fldQty=str(qty), avgPrc=px, ordSt="complete")
            pos = self.positions.setdefault(o["_tok"], {"qty": D(0), "avg": px})
            pos["qty"] += qty if buy else -qty
            pos["avg"] = px
            self.trades.append(
                {
                    "nOrdNo": o["nOrdNo"],
                    "exOrdId": f"X{o['nOrdNo']}",
                    "qty": str(qty),
                    "avgPrc": str(px),
                    "exTm": NOW_TEXT,
                    "trdSym": o["trdSym"],
                    "exSeg": o["exSeg"],
                    "trnsTp": o["trnsTp"],
                }
            )

    def _modify(self, b: dict[str, Any]) -> httpx.Response:
        o = self.orders.get(b["no"])
        if o is None or o["ordSt"] != "open":
            return not_ok("Order cannot be modified as it is already executed.", 1006)
        o["prc"], o["trgPrc"], o["qty"] = D(b["pr"]), D(b["tp"]), b["qt"]
        self._match(o)
        return ok(nOrdNo=o["nOrdNo"])

    def _cancel(self, no: str) -> httpx.Response:
        o = self.orders.get(no)
        if o is None or o["ordSt"] != "open":
            return not_ok("Order already cancelled or not found.", 1006)
        o["ordSt"] = "cancelled"
        return ok(nOrdNo=no)
