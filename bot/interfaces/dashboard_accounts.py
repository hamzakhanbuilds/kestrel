"""Endpoints for instruments, the trade ticket and broker accounts.

Split out of ``bot.interfaces.dashboard``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import Depends, FastAPI

from bot.interfaces.auth import (
    Session,
)
from bot.interfaces.dashboard_bodies import (
    AccountEditBody,
    AssignBody,
    DisableBody,
    TicketBody,
    TicketSendBody,
    _decimal,
)
from bot.interfaces.service import ControlPlane, jsonable

__all__ = ["register_account_routes"]


def register_account_routes(
    app: FastAPI,
    *,
    plane: ControlPlane,
    current: Callable[..., Session],
    writer: Callable[..., Session],
    run: Callable[[Callable[[], Any]], Any],
    arun: Callable[[Callable[[], Awaitable[Any]]], Awaitable[Any]],
    source: Callable[[], str],
) -> None:
    @app.get("/api/instruments")
    async def instruments(q: str = "", _: Session = Depends(current)) -> Any:
        return jsonable(run(lambda: plane.find_instruments(q[:60])))

    @app.get("/api/quote")
    async def quote(instrument: str, _: Session = Depends(current)) -> Any:
        return jsonable(run(lambda: plane.quote_of(instrument[:80])))

    @app.get("/api/ticket/accounts")
    async def ticket_accounts(instrument: str, _: Session = Depends(current)) -> Any:
        return jsonable(run(lambda: plane.ticket_accounts(instrument[:80])))

    @app.post("/api/ticket/preview")
    async def ticket_preview(body: TicketBody, s: Session = Depends(writer)) -> Any:
        form = body.model_dump(exclude={"accounts"})
        return jsonable(run(lambda: plane.ticket_preview(form, body.accounts, by=s.user)))

    @app.post("/api/ticket/send")
    async def ticket_send(body: TicketSendBody, s: Session = Depends(writer)) -> Any:
        return jsonable(
            await arun(
                lambda: plane.ticket_send(
                    body.ticket_id,
                    by=s.user,
                    source=source(),
                    code=body.code,
                    sequential=body.sequential,
                )
            )
        )

    @app.get("/api/baskets")
    async def baskets(_: Session = Depends(current)) -> Any:
        return jsonable(run(plane.baskets_recent))

    @app.get("/api/accounts/{account_id}")
    async def account_detail(account_id: str, _: Session = Depends(current)) -> Any:
        return jsonable(await arun(lambda: plane.account_detail(account_id[:40])))

    @app.post("/api/accounts/{account_id}")
    async def account_edit(
        account_id: str, body: AccountEditBody, s: Session = Depends(writer)
    ) -> Any:
        def edit() -> Any:
            return plane.account_update(
                account_id[:40],
                by=s.user,
                source=source(),
                display_name=body.display_name,
                color=body.color,
                routing_tags=body.routing_tags,
            )

        return jsonable(run(edit))

    @app.post("/api/accounts/{account_id}/strategies")
    async def account_assign(
        account_id: str, body: AssignBody, s: Session = Depends(writer)
    ) -> Any:
        weight = _decimal(body.weight, "weight") if body.weight not in (None, "") else None
        return jsonable(
            run(
                lambda: plane.account_assign(
                    account_id[:40], body.strategy_id, weight, by=s.user, source=source()
                )
            )
        )

    @app.post("/api/accounts/{account_id}/disable")
    async def account_disable(
        account_id: str, body: DisableBody, s: Session = Depends(writer)
    ) -> Any:
        return jsonable(
            await arun(
                lambda: plane.account_disable(
                    account_id[:40],
                    by=s.user,
                    source=source(),
                    confirm_open_positions=body.confirm_open_positions,
                )
            )
        )

    @app.post("/api/accounts/{account_id}/enable")
    async def account_enable(account_id: str, s: Session = Depends(writer)) -> Any:
        return jsonable(
            run(lambda: plane.account_enable(account_id[:40], by=s.user, source=source()))
        )

    @app.get("/api/accounts")
    async def accounts(_: Session = Depends(current)) -> Any:
        if (
            plane.accounts is None
        ):  # an installation without accounts set up: nothing to show, not an error
            return {"available": False, "accounts": []}
        return jsonable(await arun(plane.accounts_overview))
