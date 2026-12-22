"""A throwaway Hamza desk with simulated brokers and a scripted AI, for testing the iPhone app.

Plain HTTP on this computer only. No real broker, no real money, no AI key.
Run from the repository root:  python -m pytest ios/dev/demo_server.py -s -p no:cacheprovider
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import replace
from pathlib import Path

import uvicorn

from bot.interfaces.hamza_agent import Brain
from tests.interfaces.test_dashboard import PASSWORD, build
from tests.interfaces.test_hamza import IDEA, desk_for
from tests.interfaces.test_ticket import Env, env  # noqa: F401
from tests.conftest import *  # noqa: F403
from tests.interfaces.conftest import *  # noqa: F403
from tests.oms.conftest import *  # noqa: F403

PORT = int(os.environ.get("KESTREL_DEMO_PORT", "8799"))


async def test_serve(env: Env, tmp_path: Path) -> None:  # noqa: F811
    answer = json.dumps({"answer": "It held the same level twice, so the stop sits just under it."})
    desk, llm = desk_for(env, IDEA)
    site = build(env.plane, tmp_path, require_https=False, requests_per_minute=0)
    app = site.client.app
    gateway = desk.proposer.gateway
    desk.brains = {
        "claude": Brain("claude", "Claude", "claude-opus-5-6", 30, desk.proposer, gateway),
        "gemini": Brain("gemini", "Gemini free", "gemini-3.5-flash-lite", 10,
                        missing="Add gemini_api_key to use it"),
    }
    desk.rules = replace(desk.rules, brain="claude", model="claude-opus-5-6", every_minutes=30)

    market = ("189.25", "189.30")  # at the idea's entry until it has filled, then a little higher

    @app.middleware("http")  # type: ignore[attr-defined]
    async def fresh_price(request, call_next):  # type: ignore[no-untyped-def]
        env.rig.set_market(*market)  # the test clock moves, so quote again
        return await call_next(request)

    async def code() -> dict[str, str]:
        return {"value": site.code()}

    async def password() -> dict[str, str]:
        return {"value": PASSWORD}

    async def look() -> dict[str, str]:
        nonlocal market
        llm.script = [IDEA]
        await desk.tick()
        llm.script = [answer]
        market = ("190.80", "190.85")
        return {"value": "ok"}

    for path, handler in (("code", code), ("password", password), ("look", look)):
        app.add_api_route(f"/demo/{path}", handler)  # type: ignore[attr-defined]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning"))
    await asyncio.wait_for(server.serve(), timeout=3600)
