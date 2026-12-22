"""A throwaway Hamza desk with simulated brokers and a scripted AI, for testing the iPhone app.

Plain HTTP on this computer only. No real broker, no real money, no AI key.
Run from the repository root:  python -m pytest ios/dev/demo_server.py -s -p no:cacheprovider
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import uvicorn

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

    async def code() -> dict[str, str]:
        return {"value": site.code()}

    async def password() -> dict[str, str]:
        return {"value": PASSWORD}

    async def look() -> dict[str, str]:
        llm.script = [IDEA]
        await desk.tick()
        llm.script = [answer]
        return {"value": "ok"}

    for path, handler in (("code", code), ("password", password), ("look", look)):
        app.add_api_route(f"/demo/{path}", handler)  # type: ignore[attr-defined]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning"))
    await asyncio.wait_for(server.serve(), timeout=3600)
