"""The Google sign-in endpoints (see :mod:`bot.interfaces.google_auth`).

A refused sign-in always gets the same answer; the reason goes to the audit log.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from bot.interfaces.auth import AuthService, LoginFailedError, Session
from bot.interfaces.dashboard_bodies import GoogleAppBody
from bot.interfaces.google_auth import (
    CALLBACK_PATH,
    PENDING_LIFETIME,
    START_PATH,
    GoogleError,
    GoogleIdentity,
    GoogleSignIn,
)

__all__ = ["register_google_routes"]

_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
# A page rather than a redirect: browsers withhold a SameSite=Strict cookie from a redirect chain that began on Google.
_SIGNED_IN = '<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="0;url=/"><title>Signed in</title><a href="/">Continue</a>'
_REFUSED = '<!doctype html><meta charset="utf-8"><title>Not signed in</title><p>Google sign-in did not work. <a href="/">Sign in with your password</a>.</p>'


def register_google_routes(
    app: FastAPI,
    *,
    google: GoogleSignIn | None,
    auth: AuthService,
    client_ip: Callable[[Request], str],
    clock: Callable[[], datetime],
    record: Callable[..., None],
    start_session: Callable[[Response, str, Session], dict[str, Any]],
) -> None:
    @app.get("/api/auth/google/status")
    async def google_status() -> dict[str, bool]:
        return {"enabled": google is not None and auth.google_linked()}

    if google is None:
        return
    signin = google
    cookie = "google_state"

    def refused(request: Request, reason: str) -> Response:
        record("google_login_failed", ip=client_ip(request), reason=reason)
        return HTMLResponse(_REFUSED, status_code=401)

    def sign_in(response: Response, identity: GoogleIdentity, request: Request) -> dict[str, Any]:
        token, session = auth.login_google(
            identity.sub,
            identity.email,
            authoritative=identity.authoritative,
            ip=client_ip(request),
            now=clock(),
        )
        record("google_login", user=session.user, ip=session.ip)
        return start_session(response, token, session)

    @app.get(START_PATH)
    async def start(app: str = "", challenge: str = "") -> Response:
        if app and not _CHALLENGE.fullmatch(challenge):
            raise HTTPException(400, "an app must send a PKCE S256 challenge")
        url, browser = signin.start(clock(), app_challenge=challenge if app else None)
        response = RedirectResponse(url, status_code=303)
        # Lax, not Strict: this cookie has to come back on the top-level navigation from Google
        response.set_cookie(
            cookie, browser, httponly=True, secure=True, samesite="lax",
            max_age=int(PENDING_LIFETIME.total_seconds()), path=CALLBACK_PATH,
        )  # fmt: skip
        return response

    @app.get(CALLBACK_PATH)
    async def callback(request: Request, code: str = "", state: str = "") -> Response:
        try:
            identity, challenge = await signin.finish(
                code, state, request.cookies.get(cookie, ""), clock()
            )
            if challenge is None:
                response: Response = HTMLResponse(_SIGNED_IN)
                sign_in(response, identity, request)
            else:
                # refuse a stranger here; the session itself is made when the app redeems the code
                auth.check_google(identity.sub, identity.email, identity.authoritative)
                handoff = signin.hand_off(identity, challenge, clock())
                response = RedirectResponse(
                    f"{signin.app_redirect}?code={handoff}", status_code=303
                )
        except GoogleError as exc:
            response = refused(request, str(exc))
        except LoginFailedError as exc:
            response = refused(request, exc.reason)
        response.delete_cookie(cookie, path=CALLBACK_PATH)
        return response

    @app.post("/api/auth/google/app")
    async def app_session(
        body: GoogleAppBody, request: Request, response: Response
    ) -> dict[str, Any]:
        try:
            return sign_in(response, signin.redeem(body.code, body.verifier, clock()), request)
        except (GoogleError, LoginFailedError) as exc:
            reason = exc.reason if isinstance(exc, LoginFailedError) else str(exc)
            record("google_login_failed", ip=client_ip(request), reason=reason)
            raise HTTPException(401, "invalid credentials") from None
