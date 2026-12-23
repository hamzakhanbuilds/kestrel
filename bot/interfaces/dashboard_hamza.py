"""The Hamza desk's endpoints.

Split out of ``bot.interfaces.dashboard``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import Depends, FastAPI, HTTPException

from bot.interfaces.auth import (
    Session,
)
from bot.interfaces.dashboard_bodies import (
    ApproveBody,
    ArmBody,
    BrainBody,
    ChatBody,
    IdeaBody,
)
from bot.interfaces.hamza_agent import ChatError
from bot.interfaces.service import ControlPlane, jsonable

__all__ = ["register_hamza_routes"]


def register_hamza_routes(
    app: FastAPI,
    *,
    plane: ControlPlane,
    current: Callable[..., Session],
    writer: Callable[..., Session],
    run: Callable[[Callable[[], Any]], Any],
    arun: Callable[[Callable[[], Awaitable[Any]]], Awaitable[Any]],
    source: Callable[[], str],
    remember: Callable[[str], None] = lambda _: None,
) -> None:
    # ------------------------------------------------------------------ the Hamza desk
    def need_desk() -> Any:
        if plane.hamza is None:
            raise HTTPException(
                501, "The Hamza screen is off. Turn on `ai` and `ai.hamza` in the configuration."
            )
        return plane.hamza

    @app.get("/api/hamza")
    async def hamza_state(_: Session = Depends(current)) -> Any:
        return jsonable(run(need_desk().state))

    @app.get("/api/hamza/report")
    async def hamza_report(_: Session = Depends(current)) -> Any:
        return jsonable(run(need_desk().report))

    @app.get("/api/hamza/journal")
    async def hamza_journal(_: Session = Depends(current)) -> Any:
        return jsonable(run(need_desk().journal_entries))

    @app.post("/api/hamza/reset")
    async def hamza_reset(body: ArmBody, s: Session = Depends(writer)) -> dict[str, bool]:
        run(lambda: need_desk().reset(body.code, by=s.user, source=source()))
        return {"ok": True}

    @app.post("/api/hamza/backtest")
    async def hamza_backtest(
        stand_in: bool = False, s: Session = Depends(writer)
    ) -> dict[str, bool]:
        desk = need_desk()

        async def start() -> None:
            desk.start_backtest(by=s.user, source=source(), stand_in=stand_in)

        await arun(start)
        return {"ok": True}

    @app.post("/api/hamza/on")
    async def hamza_on(s: Session = Depends(writer)) -> dict[str, bool]:
        run(lambda: need_desk().on(by=s.user, source=source()))
        return {"ok": True}

    @app.post("/api/hamza/off")
    async def hamza_off(s: Session = Depends(writer)) -> dict[str, bool]:
        desk = need_desk()
        await arun(lambda: desk.off(by=s.user, source=source()))
        return {"ok": True}

    @app.post("/api/hamza/arm")
    async def hamza_arm(body: ArmBody, s: Session = Depends(writer)) -> dict[str, bool]:
        run(lambda: need_desk().arm(body.code, by=s.user, source=source()))
        return {"ok": True}

    @app.post("/api/hamza/approve")
    async def hamza_approve(body: ApproveBody, s: Session = Depends(writer)) -> dict[str, bool]:
        desk = need_desk()
        await arun(lambda: desk.approve(body.id, body.code, by=s.user, source=source()))
        return {"ok": True}

    @app.post("/api/hamza/skip")
    async def hamza_skip(body: IdeaBody, s: Session = Depends(writer)) -> dict[str, bool]:
        run(lambda: need_desk().skip(body.id, by=s.user, source=source()))
        return {"ok": True}

    @app.post("/api/hamza/brain")
    async def hamza_brain(body: BrainBody, s: Session = Depends(writer)) -> dict[str, bool]:
        run(lambda: need_desk().set_brain(body.brain, by=s.user, source=source()))
        remember(body.brain)  # so a restart keeps the choice
        return {"ok": True}

    @app.post("/api/hamza/chat")
    async def hamza_chat(body: ChatBody, s: Session = Depends(writer)) -> dict[str, bool]:
        desk = need_desk()
        try:
            await arun(lambda: desk.ask(body.text))
        except ChatError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"ok": True}

    @app.post("/api/hamza/disarm")
    async def hamza_disarm(s: Session = Depends(writer)) -> dict[str, bool]:
        desk = need_desk()
        await arun(lambda: desk.disarm(by=s.user, source=source()))
        return {"ok": True}
