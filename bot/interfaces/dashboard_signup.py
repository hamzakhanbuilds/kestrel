"""First-run "create your account" on the dashboard: the web form of ``bot auth <user>``.

It exists only while there is no account, and only for a browser on the computer Kestrel runs on:
whoever creates the first account controls the bot, so nobody on the network may get there first.
"""

from __future__ import annotations

import base64
import io
from collections.abc import Callable
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import segno
from fastapi import FastAPI, HTTPException, Request, Response

from bot.interfaces.auth import AuthError, AuthService, LoginFailedError, Session
from bot.interfaces.dashboard_bodies import SignupBody, SignupConfirmBody

__all__ = ["at_this_computer", "register_signup_routes"]

_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})
# Anything that says "I carried this request for someone else" (tailscale serve, tunnels, reverse proxies).
_PROXY_HEADERS = (
    "forwarded",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-real-ip",
    "cf-connecting-ip",
)


def at_this_computer(request: Request) -> bool:
    """A direct connection from this machine, to a local name (which also stops DNS rebinding)."""
    peer = request.client.host if request.client else ""
    host = urlsplit(f"//{request.headers.get('host', '')}").hostname or ""
    return (
        peer in _LOOPBACK
        and host in _LOOPBACK
        and not any(h in request.headers for h in _PROXY_HEADERS)
    )


def _qr(uri: str) -> str:
    """The code as an SVG ``data:`` address: drawn here, so the secret goes to no other service."""
    out = io.BytesIO()
    segno.make(uri, error="m").save(out, kind="svg", scale=5, border=3, light="#ffffff")
    return "data:image/svg+xml;base64," + base64.b64encode(out.getvalue()).decode()


def register_signup_routes(
    app: FastAPI,
    *,
    auth: AuthService,
    client_ip: Callable[[Request], str],
    clock: Callable[[], datetime],
    record: Callable[..., None],
    start_session: Callable[[Response, str, Session], dict[str, Any]],
) -> None:
    def first_run(request: Request) -> None:
        origin = request.headers.get("origin")
        if origin is not None and origin.split("://", 1)[-1] != request.headers.get("host", ""):
            raise HTTPException(403, "cross-origin request refused")
        if not at_this_computer(request):
            raise HTTPException(403, "create the account on the computer Kestrel runs on")
        if auth.has_users():
            raise HTTPException(409, "an account already exists: sign in")

    @app.post("/api/signup")
    async def signup(body: SignupBody, request: Request) -> dict[str, str]:
        first_run(request)
        try:
            enrollment = auth.enroll(body.user, body.password)
        except AuthError as exc:
            raise HTTPException(400, str(exc)) from None
        record("signup_started", user=enrollment.user, ip=client_ip(request))
        return {
            "user": enrollment.user,
            "secret": enrollment.secret_base32,
            "uri": enrollment.otpauth_uri,
            "qr": _qr(enrollment.otpauth_uri),
        }

    @app.post("/api/signup/confirm")
    async def confirm(
        body: SignupConfirmBody, request: Request, response: Response
    ) -> dict[str, Any]:
        first_run(request)
        try:
            token, session = auth.finish_signup(body.user, body.code, client_ip(request), clock())
        except AuthError as exc:
            raise HTTPException(400, str(exc)) from None
        except LoginFailedError as exc:
            raise HTTPException(429 if exc.locked else 403, str(exc)) from None
        record("signup", user=session.user, ip=session.ip)
        return start_session(response, token, session)
