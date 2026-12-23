"""The only door testers have: ``POST /v1/trades``.  It takes trades in and gives nothing out.

This is the one part of the monitor that is meant to be reachable from the internet (through ``tailscale funnel``), so it has a single
route, no documentation pages, a size limit, and answers that never repeat what was sent.
"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from bot.monitor.store import MonitorStore
from bot.sharing.wire import MAX_BODY_BYTES, PATH, ShareBatch

__all__ = ["create_ingest"]


def _answer(status: int, text: str) -> JSONResponse:
    return JSONResponse({"result": text}, status_code=status)


def create_ingest(store: MonitorStore) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.post(PATH)
    async def receive(request: Request) -> JSONResponse:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        tester = store.tester_for(token) if scheme.lower() == "bearer" and token else None
        if tester is None:
            return _answer(401, "unknown invite")
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY_BYTES:
                return _answer(413, "too large")
        try:
            batch = ShareBatch.model_validate_json(bytes(body))
        except (ValidationError, ValueError):
            return _answer(422, "rejected")  # deliberately without the reason or the input
        try:
            store.save(tester, batch)
        except OverflowError:
            return _answer(507, "full")
        return _answer(200, "accepted")

    return app
