"""Hamza's screen: GET only, for this computer only.

It answers only when addressed as ``127.0.0.1`` or ``localhost``, so it stays private even if someone points a tunnel at its port by
mistake, and a web page in the same browser cannot reach it by renaming itself (DNS rebinding).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, PlainTextResponse

from bot.monitor.store import MonitorStore

__all__ = ["create_view", "summarise"]

STATIC = Path(__file__).parent / "static"
# The /hamza look: its colour tokens and logo, read as files (nothing of the dashboard is imported).
DESK = Path(__file__).parents[1] / "interfaces" / "static"
RECENT = 200
_LOCAL = ("127.0.0.1", "localhost")
_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
    "base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def summarise(store: MonitorStore, today: str | None = None) -> dict[str, Any]:
    """Totals per tester, mode and currency (paper and live, or two currencies, are never added together)."""
    day = today or datetime.now(UTC).date().isoformat()
    trades = store.trades()
    totals: dict[tuple[str, str, str], dict[str, Any]] = {}
    for t in trades:
        key = (t["tester"], t["mode"], t["currency"])
        row = totals.setdefault(
            key,
            {"tester": key[0], "mode": key[1], "currency": key[2], "trades": 0, "wins": 0,
             "pnl": Decimal(0), "today": Decimal(0), "costs": Decimal(0)},
        )  # fmt: skip
        pnl = Decimal(t["pnl"])
        row["trades"] += 1
        row["wins"] += pnl > 0
        row["pnl"] += pnl
        row["costs"] += Decimal(t["costs"])
        if t["closed_at"].startswith(day):
            row["today"] += pnl
    return {
        "testers": store.testers(),
        "totals": [
            {k: format(v, "f") if isinstance(v, Decimal) else v for k, v in totals[key].items()}
            for key in sorted(totals)
        ],
        "recent": trades[:RECENT],
    }


def create_view(store: MonitorStore) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def local_only(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.url.hostname not in _LOCAL:
            return PlainTextResponse("this screen is for this computer only", status_code=421)
        response = await call_next(request)
        response.headers.update(_HEADERS)
        return response

    @app.get("/")
    def page() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    @app.get("/monitor.js")
    def script() -> FileResponse:
        return FileResponse(STATIC / "monitor.js", media_type="text/javascript")

    @app.get("/monitor.css")
    def style() -> FileResponse:
        return FileResponse(STATIC / "monitor.css", media_type="text/css")

    @app.get("/tokens.css")
    def tokens() -> FileResponse:
        return FileResponse(DESK / "tokens.css", media_type="text/css")

    @app.get("/logo.svg")
    def logo() -> FileResponse:
        return FileResponse(DESK / "logo.svg", media_type="image/svg+xml")

    @app.get("/api/summary")
    def summary() -> dict[str, Any]:
        return summarise(store)

    return app
