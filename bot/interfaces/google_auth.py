"""Sign in with Google: one extra way into the dashboard, for one linked account.  Off unless configured.

The server does the whole exchange (authorization code flow with PKCE, ``state`` and ``nonce``), so no page or app ever sees a
Google token.  The ID token comes straight from Google's token endpoint over TLS, in a request authenticated with the client
secret, so its claims are checked but its signature is not (Google's OpenID Connect guide allows exactly this case).  Never pass
this module a token that arrived by any other route.

Who gets in: ``bot google link <user>`` records one e-mail address against one dashboard user.  The first sign-in with that
address pins Google's permanent account id (``sub``); from then on only that id is accepted.

A native app opens :data:`START_PATH` in the system browser (Google refuses embedded web views) with a ``challenge``; Google
returns to the server, the server returns to the app with a one-time code, and the app trades that code plus the matching
``verifier`` for its own session.  Another program that sees the code cannot use it without the verifier.

This never stands in for the authenticator code that dangerous actions ask for.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx

from bot.core.secrets import Secret

__all__ = [
    "CALLBACK_PATH",
    "START_PATH",
    "GoogleError",
    "GoogleIdentity",
    "GoogleSignIn",
    "challenge_of",
]

AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105 - an address, not a secret
ISSUERS = ("https://accounts.google.com", "accounts.google.com")
START_PATH = "/api/auth/google/start"
CALLBACK_PATH = "/api/auth/google/callback"
PENDING_LIFETIME = timedelta(minutes=10)
HANDOFF_LIFETIME = timedelta(seconds=60)
_MAX_PENDING = 64  # starting a sign-in needs no login, so what it can make us remember is bounded


class GoogleError(RuntimeError):
    """A sign-in that must be refused.  The message is for the audit log, never for the browser."""


@dataclass(frozen=True)
class GoogleIdentity:
    sub: str
    email: str
    authoritative: bool  # Google itself runs this address (gmail.com or a Workspace domain)


@dataclass(frozen=True)
class _Pending:
    nonce: str
    verifier: str
    browser: str
    app_challenge: str | None
    expires: datetime


@dataclass(frozen=True)
class _Handoff:
    identity: GoogleIdentity
    challenge: str
    expires: datetime


def challenge_of(verifier: str) -> str:
    """The PKCE S256 challenge of a verifier: unpadded base64url of its SHA-256."""
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")


class GoogleSignIn:
    def __init__(
        self,
        client_id: str,
        client_secret: Secret,
        public_url: str,
        *,
        app_redirect: str = "kestrel://signin",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.client_id, self._secret = client_id, client_secret
        self.redirect_uri = public_url.rstrip("/") + CALLBACK_PATH
        self.app_redirect = app_redirect
        self._transport = transport
        self._pending: dict[str, _Pending] = {}
        self._handoffs: dict[str, _Handoff] = {}
        self._lock = threading.Lock()

    def start(self, now: datetime, *, app_challenge: str | None = None) -> tuple[str, str]:
        """Returns ``(Google's address to send the browser to, value for the browser-binding cookie)``."""
        state, browser = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        nonce, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        with self._lock:
            self._pending = {k: v for k, v in self._pending.items() if v.expires > now}
            while len(self._pending) >= _MAX_PENDING:
                del self._pending[next(iter(self._pending))]
            self._pending[state] = _Pending(
                nonce, verifier, browser, app_challenge, now + PENDING_LIFETIME
            )
        query = urlencode(
            {
                "client_id": self.client_id,
                "redirect_uri": self.redirect_uri,
                "response_type": "code",
                "scope": "openid email",
                "state": state,
                "nonce": nonce,
                "code_challenge": challenge_of(verifier),
                "code_challenge_method": "S256",
                "prompt": "select_account",
            }
        )
        return f"{AUTHORIZE_URL}?{query}", browser

    async def finish(
        self, code: str, state: str, browser: str, now: datetime
    ) -> tuple[GoogleIdentity, str | None]:
        """Google sent the browser back.  Returns ``(who signed in, the app's challenge if an app asked)``."""
        with self._lock:
            pending = self._pending.pop(state, None)  # single use, whatever happens next
        if pending is None or pending.expires <= now:
            raise GoogleError("unknown or expired state")
        if not secrets.compare_digest(browser.encode(), pending.browser.encode()):
            raise GoogleError("the sign-in was started in another browser")
        claims = await self._exchange(code, pending.verifier)
        return self._identity(claims, pending.nonce, now), pending.app_challenge

    async def _exchange(self, code: str, verifier: str) -> dict[str, Any]:
        form = {
            "code": code,
            "client_id": self.client_id,
            "client_secret": self._secret.reveal(),
            "redirect_uri": self.redirect_uri,
            "grant_type": "authorization_code",
            "code_verifier": verifier,
        }
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=10) as client:
                response = await client.post(TOKEN_URL, data=form)
        except httpx.HTTPError as exc:
            raise GoogleError(f"could not reach Google ({type(exc).__name__})") from None
        if response.status_code != 200:
            raise GoogleError(f"Google refused the code (HTTP {response.status_code})")
        try:
            payload = str(response.json()["id_token"]).split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        except (ValueError, KeyError, IndexError, TypeError):
            raise GoogleError("Google's answer had no readable ID token") from None
        if not isinstance(claims, dict):
            raise GoogleError("Google's answer had no readable ID token")
        return claims

    def _identity(self, claims: dict[str, Any], nonce: str, now: datetime) -> GoogleIdentity:
        if claims.get("iss") not in ISSUERS:
            raise GoogleError("wrong issuer")
        if claims.get("aud") != self.client_id:
            raise GoogleError("the token was issued to another application")
        expires = claims.get("exp")
        if not isinstance(expires, int | float) or expires <= now.timestamp():
            raise GoogleError("the token has expired")
        if claims.get("nonce") != nonce:
            raise GoogleError("wrong nonce")
        sub, email = claims.get("sub"), claims.get("email")
        if not isinstance(sub, str) or not sub or not isinstance(email, str) or not email:
            raise GoogleError("the token names no account")
        if claims.get("email_verified") is not True:
            raise GoogleError("Google has not verified that e-mail address")
        email = email.lower()
        return GoogleIdentity(sub, email, email.endswith("@gmail.com") or bool(claims.get("hd")))

    # ------------------------------------------------------------------ handing over to a native app
    def hand_off(self, identity: GoogleIdentity, challenge: str, now: datetime) -> str:
        code = secrets.token_urlsafe(32)
        with self._lock:
            self._handoffs = {k: v for k, v in self._handoffs.items() if v.expires > now}
            self._handoffs[code] = _Handoff(identity, challenge, now + HANDOFF_LIFETIME)
        return code

    def redeem(self, code: str, verifier: str, now: datetime) -> GoogleIdentity:
        with self._lock:
            handoff = self._handoffs.pop(code, None)
        if handoff is None or handoff.expires <= now:
            raise GoogleError("unknown or expired app code")
        if not secrets.compare_digest(challenge_of(verifier).encode(), handoff.challenge.encode()):
            raise GoogleError("wrong app verifier")
        return handoff.identity
