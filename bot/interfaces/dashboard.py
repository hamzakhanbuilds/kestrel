"""The web dashboard (TASK 4 Part D): FastAPI, one responsive page, password + TOTP login.

Everything the page does goes through :class:`bot.interfaces.service.ControlPlane`, the same operations the CLI and Telegram use.
Security, in the order a request meets it:

1. **HTTPS only.**  A plain-HTTP request is refused (``require_https``); behind a TLS-terminating proxy the scheme is believed only
   from a configured trusted proxy.  Cookies are ``Secure``, ``HttpOnly`` and ``SameSite=Strict``.
2. **IP allowlist** (optional): other addresses get 403 before anything else, including the login page's data endpoints.
3. **Session:** every ``/api`` route except login needs a valid session (idle timeout, absolute lifetime, bound to the address).
4. **CSRF:** every state-changing request needs the session's token in ``X-CSRF-Token`` and, when the browser sends an ``Origin``,
   it must match the host.
5. **Re-authentication for dangerous actions:** re-arming, switching mode, saving limits, approving a strategy version and turning
   the ramp-up off need a fresh single-use 2FA code in the request itself.  The kill switch (freeze, flatten) does not: it only
   ever makes the account safer.

Responses carry a strict Content-Security-Policy (no inline script or style, no external resources), ``no-store`` caching for the
API and the usual hardening headers.  Error messages never include stack traces.
"""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import html
import inspect
import ipaddress
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from bot.core.enums import Mode
from bot.core.journal import EventType, NewEvent
from bot.core.money import Money
from bot.interfaces.auth import (
    AuthService,
    LoginFailedError,
    RequestRateLimiter,
    Session,
    resolve_client_ip,
)
from bot.interfaces.connect import BrokerConnector, ConnectError
from bot.interfaces.explain import describe_preflight
from bot.interfaces.guide import Guide
from bot.interfaces.hamza_agent import ChatError
from bot.interfaces.metrics import CONTENT_TYPE as METRICS_TYPE
from bot.interfaces.metrics import render_metrics
from bot.interfaces.pdf_reports import write_report_pdf
from bot.interfaces.preferences import PreferencesStore
from bot.interfaces.reports import PERIODS, build_report
from bot.interfaces.service import ControlError, ControlPlane, FeatureUnavailableError, jsonable
from bot.risk.limits import profile_limits

__all__ = ["DashboardConfig", "create_dashboard", "serve"]

STATIC = Path(__file__).parent / "static"
CONTENT_TYPES = {
    "index.html": "text/html; charset=utf-8",
    "hamza.html": "text/html; charset=utf-8",
    "hamza.css": "text/css; charset=utf-8",
    "hamza.js": "text/javascript; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "style.css": "text/css; charset=utf-8",
    "tokens.css": "text/css; charset=utf-8",
    "components.css": "text/css; charset=utf-8",
    "components.js": "text/javascript; charset=utf-8",
    "shell.js": "text/javascript; charset=utf-8",
    "shell.css": "text/css; charset=utf-8",
    "easy.js": "text/javascript; charset=utf-8",
    "learn.js": "text/javascript; charset=utf-8",
    "safety.js": "text/javascript; charset=utf-8",
    "connect.js": "text/javascript; charset=utf-8",
    "ask.js": "text/javascript; charset=utf-8",
    "gate.js": "text/javascript; charset=utf-8",
    "moments.js": "text/javascript; charset=utf-8",
    "i18n.js": "text/javascript; charset=utf-8",
    "accounts.js": "text/javascript; charset=utf-8",
    "accounts.css": "text/css; charset=utf-8",
    "msg-en.json": "application/json",
    "msg-ar.json": "application/json",
    "msg-hi.json": "application/json",
    "brokers.json": "application/json",
    "lessons.json": "application/json",
    "glossary.json": "application/json",
    "design.html": "text/html; charset=utf-8",
    "design.css": "text/css; charset=utf-8",
    "design.js": "text/javascript; charset=utf-8",
    "sw.js": "text/javascript; charset=utf-8",
    "offline.html": "text/html; charset=utf-8",
    "icon-192.png": "image/png",
    "icon-512.png": "image/png",
    "icon-maskable-512.png": "image/png",
    "apple-touch-icon.png": "image/png",
    "logo.svg": "image/svg+xml",
    "favicon.svg": "image/svg+xml",
    "mascot.png": "image/png",
}
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; manifest-src 'self'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


@dataclass(frozen=True)
class DashboardConfig:
    require_https: bool = True
    cookie_name: str = "bot_session"
    max_body_bytes: int = 64 * 1024
    requests_per_minute: int = 60  # G-19: per-IP request rate limit; 0 disables
    metrics_token: str | None = None  # G-01: bearer token for /metrics; None disables the endpoint
    product_name: str = "Kestrel"  # G-20: white-label: shown in the page title and header


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LoginBody(_Strict):
    user: str = Field(max_length=64)
    password: str = Field(max_length=256)
    code: str = Field(max_length=8)


class StrategyBody(_Strict):
    strategy_id: str = Field(max_length=64)


class ReasonBody(_Strict):
    reason: str = Field(default="from the dashboard", max_length=200)


class CodeBody(_Strict):
    code: str = Field(max_length=8)


class ScopeBody(_Strict):
    """Which accounts a kill-switch action covers: one account, every account at one broker, or all."""

    scope: Literal["account", "broker", "all"]
    target: str | None = Field(default=None, max_length=40)


class ArmBody(_Strict):
    code: str = Field(max_length=10)


class BrainBody(_Strict):
    brain: str = Field(max_length=20)


class ChatBody(_Strict):
    text: str = Field(max_length=500)


class TicketBody(_Strict):
    instrument_key: str = Field(max_length=80)
    side: Literal["buy", "sell"]
    limit_price: str = Field(max_length=32)
    stop_price: str = Field(max_length=32)
    target_price: str | None = Field(default=None, max_length=32)
    accounts: list[str] = Field(max_length=40)


class TicketSendBody(_Strict):
    ticket_id: str = Field(max_length=40)
    code: str | None = Field(default=None, max_length=8)
    sequential: bool = False


class AccountEditBody(_Strict):
    display_name: str | None = Field(default=None, max_length=60)
    color: str | None = Field(default=None, max_length=12)
    routing_tags: list[str] | None = Field(default=None, max_length=20)


class AssignBody(_Strict):
    strategy_id: str = Field(max_length=64)
    weight: str | None = Field(default=None, max_length=8)  # empty or 0 removes the assignment


class DisableBody(_Strict):
    confirm_open_positions: bool = False


class KillBody(ScopeBody):
    action: Literal["freeze", "flatten"]
    reason: str = Field(default="from the dashboard", max_length=200)


class RearmScopeBody(ScopeBody, CodeBody):
    pass


class DrawdownBody(CodeBody):
    equity: str = Field(max_length=32)
    currency: str = Field(max_length=8)


class ModeBody(CodeBody):
    target: Mode
    flatten: bool = False
    confirm_open_positions: bool = False


class CloseBody(_Strict):
    adapter: str = Field(max_length=64)
    instrument_key: str = Field(max_length=80)
    fraction: str = Field(default="1", max_length=12)


class RejectBody(_Strict):
    reason: str = Field(min_length=1, max_length=200)


class ResolveBody(_Strict):
    adapter: str = Field(max_length=64)
    instrument_key: str = Field(max_length=80)


class ExportBody(_Strict):
    kind: str = Field(max_length=40)
    fmt: str = Field(default="csv", pattern="^(csv|json)$")


class LimitsBody(CodeBody):
    profile: str | None = Field(default=None, max_length=16)
    overrides: dict[str, Any] = Field(default_factory=dict, max_length=40)


class GuideBody(_Strict):
    question: str = Field(default="", max_length=400)
    kind: Literal["question", "recap"] = "question"
    event_seq: int | None = Field(default=None, ge=1)
    lang: str = Field(default="en", max_length=5)


class BrokerTestBody(CodeBody):
    adapter: str = Field(max_length=32)
    label: str = Field(default="", max_length=32)
    live: bool = False
    credentials: dict[str, str] = Field(default_factory=dict, max_length=20)


class BrokerConnectBody(_Strict):
    pending: str = Field(max_length=64)
    owner_attested: bool = False
    instruments: list[str] = Field(default_factory=list, max_length=200)


class RampBody(CodeBody):
    text: str = Field(max_length=500)


class AlertBody(_Strict):
    kind: str = Field(max_length=24)
    threshold: str = Field(max_length=24)
    instrument_key: str | None = Field(default=None, max_length=80)


class TextBody(_Strict):
    text: str = Field(min_length=1, max_length=500)


class QuestionBody(_Strict):
    question: str = Field(min_length=1, max_length=500)


class TokenBody(_Strict):
    token: str = Field(min_length=1, max_length=64)


class BacktestBody(StrategyBody):
    pass


def _decimal(text: str, what: str) -> Decimal:
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise HTTPException(400, f"{what} is not a number") from None
    if not value.is_finite():
        raise HTTPException(400, f"{what} is not a finite number")
    return value


def create_dashboard(
    plane: ControlPlane,
    auth: AuthService,
    *,
    config: DashboardConfig | None = None,
    now: Callable[[], datetime] | None = None,
    preferences: PreferencesStore | None = None,
    connector: BrokerConnector | None = None,
    guide: Guide | None = None,
) -> FastAPI:
    cfg = config or DashboardConfig()
    # display preferences live next to the login store unless the caller gives a place (Task 8)
    prefs = preferences or PreferencesStore(auth._store.path.parent)
    helper = guide or Guide(plane, lambda: getattr(getattr(plane, "ai", None), "gateway", None))
    clock: Callable[[], datetime] = now or plane.clock.now
    _rate_limiter = (
        RequestRateLimiter(max_requests=cfg.requests_per_minute)
        if cfg.requests_per_minute > 0
        else None
    )
    app = FastAPI(title=cfg.product_name, docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, exc: RequestValidationError) -> JSONResponse:
        """FastAPI's default answer echoes the submitted body, which for the broker form would hand a key back (and into any
        proxy log). Say which fields are wrong, never what was typed."""
        fields = sorted(
            {".".join(str(part) for part in e["loc"][1:]) or "body" for e in exc.errors()}
        )
        return JSONResponse(
            {"detail": "Some details are missing or not in the right form: " + ", ".join(fields)},
            status_code=422,
        )

    pages = {name: (STATIC / name).read_bytes() for name in CONTENT_TYPES}
    for templated in ("index.html", "design.html", "hamza.html"):
        pages[templated] = pages[templated].replace(
            b"{{product_name}}", html.escape(cfg.product_name).encode()
        )

    def client_ip(request: Request) -> str:
        peer = request.client.host if request.client else "unknown"
        return resolve_client_ip(
            peer, request.headers.get("x-forwarded-for"), auth.config.trusted_proxies
        )

    def scheme(request: Request) -> str:
        peer = request.client.host if request.client else ""
        if auth.config.trusted_proxies and request.headers.get("x-forwarded-proto"):
            try:
                peer_ip = ipaddress.ip_address(peer)
                if any(
                    peer_ip in ipaddress.ip_network(p, strict=False)
                    for p in auth.config.trusted_proxies
                ):
                    return request.headers["x-forwarded-proto"].split(",")[-1].strip()
            except ValueError:
                pass
        return request.url.scheme

    def record(event: str, **details: object) -> None:
        with contextlib.suppress(
            Exception
        ):  # auditing a login must not itself take the dashboard down
            plane.journal.append(
                NewEvent(event_type=EventType.SYSTEM, payload={"auth": event, **details})
            )

    @app.middleware("http")
    async def guard(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        ip = client_ip(request)
        if auth.config.ip_allowlist and not auth._address_allowed(ip):
            response: Response = JSONResponse({"detail": "forbidden"}, status_code=403)
        elif _rate_limiter is not None and not _rate_limiter.is_allowed(ip, clock()):
            response = JSONResponse({"detail": "rate limit exceeded"}, status_code=429)
        elif cfg.require_https and scheme(request) != "https":
            response = JSONResponse({"detail": "HTTPS is required"}, status_code=400)
        elif int(request.headers.get("content-length", "0") or 0) > cfg.max_body_bytes:
            response = JSONResponse({"detail": "request too large"}, status_code=413)
        else:
            try:
                response = await call_next(request)
            except Exception:  # never leak internals
                response = JSONResponse({"detail": "internal error"}, status_code=500)
        response.headers["Content-Security-Policy"] = CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if request.url.path.startswith("/api"):
            response.headers["Cache-Control"] = "no-store"
        if cfg.require_https:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return response

    # ------------------------------------------------------------------ static
    # Static files only (never an API answer: compressing secrets-bearing JSON invites BREACH-style guessing) are compressed once at
    # start-up and carry an ETag, so a repeat visit is a tiny "not modified" instead of the whole file again.
    def compressible(
        name: str,
    ) -> bool:  # text, scripts, JSON and SVG shrink well; PNG is already compressed
        kind = CONTENT_TYPES[name].split(";")[0]
        return kind.startswith(("text/", "application/")) or kind == "image/svg+xml"

    tags = {n: hashlib.sha256(b).hexdigest()[:20] for n, b in pages.items()}
    packed = {n: gzip.compress(b, 9, mtime=0) for n, b in pages.items() if compressible(n)}

    def page(name: str, request: Request | None = None) -> Response:
        media = CONTENT_TYPES[name].split(";")[0]
        tag = tags[name]
        headers = {"Cache-Control": "no-cache", "ETag": f'"{tag}"', "Vary": "Accept-Encoding"}
        if request is not None and request.headers.get("if-none-match", "").strip('W/" ') == tag:
            return Response(status_code=304, headers=headers)
        gz = packed.get(name)
        if (
            gz is not None
            and request is not None
            and "gzip" in request.headers.get("accept-encoding", "")
            and len(gz) < len(pages[name])
        ):
            return Response(gz, media_type=media, headers={**headers, "Content-Encoding": "gzip"})
        return Response(pages[name], media_type=media, headers=headers)

    @app.get("/", include_in_schema=False)
    async def index(request: Request) -> Response:
        return page("index.html", request)

    @app.get("/hamza", include_in_schema=False)
    async def hamza_screen(request: Request) -> Response:
        """The one-screen desk. The page holds no data; every read behind it needs a sign-in."""
        return page("hamza.html", request)

    @app.get("/design", include_in_schema=False)
    async def design(request: Request) -> Response:
        """The component gallery (Task 8). Static and illustrative only: it reads no account data."""
        return page("design.html", request)

    @app.get("/manifest.webmanifest", include_in_schema=False)
    async def manifest() -> Response:
        """The installable-app description.  Public and static in content (no account data); the name is the licensed
        product name, so a white-label install shows its own name on the phone's home screen."""
        name = cfg.product_name
        document = {
            "name": name,
            "short_name": name[:12],
            "description": "Your rules, kept: status, positions, risk limits and the kill switch for your trading bot.",
            "start_url": "/",
            "scope": "/",
            "display": "standalone",
            "orientation": "portrait",
            "background_color": "#10202B",
            "theme_color": "#10202B",
            "icons": [
                {
                    "src": "/static/icon-192.png",
                    "sizes": "192x192",
                    "type": "image/png",
                    "purpose": "any",
                },
                {
                    "src": "/static/icon-512.png",
                    "sizes": "512x512",
                    "type": "image/png",
                    "purpose": "any",
                },
                {
                    "src": "/static/icon-maskable-512.png",
                    "sizes": "512x512",
                    "type": "image/png",
                    "purpose": "maskable",
                },
            ],
        }
        return JSONResponse(
            document,
            media_type="application/manifest+json",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/sw.js", include_in_schema=False)
    async def service_worker(request: Request) -> Response:
        return page("sw.js", request)  # at the root so its scope is the whole app

    @app.get("/static/{name}", include_in_schema=False)
    async def static(name: str, request: Request) -> Response:
        if name not in pages or name in ("index.html", "design.html", "hamza.html"):
            raise HTTPException(404, "not found")
        return page(name, request)

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, bool]:
        return {
            "ok": True
        }  # the kill switch is reachable through this process: used by the live preflight

    # ------------------------------------------------------------------ auth
    def current(request: Request) -> Session:
        session = auth.authenticate(
            request.cookies.get(cfg.cookie_name), client_ip(request), clock()
        )
        if session is None:
            raise HTTPException(401, "sign in required")
        return session

    def writer(request: Request, session: Session = Depends(current)) -> Session:
        sent = request.headers.get("x-csrf-token", "")
        if not secrets.compare_digest(sent.encode(), session.csrf.encode()):
            raise HTTPException(403, "missing or wrong CSRF token")
        origin = request.headers.get("origin")
        if origin is not None and origin.split("://", 1)[-1] != request.headers.get("host", ""):
            raise HTTPException(403, "cross-origin request refused")
        return session

    @app.post("/api/login")
    async def login(body: LoginBody, request: Request, response: Response) -> dict[str, Any]:
        ip = client_ip(request)
        try:
            token, session = auth.login(body.user, body.password, body.code, ip, clock())
        except LoginFailedError as exc:
            record("login_failed", user=body.user[:64], ip=ip, reason=exc.reason)
            raise HTTPException(
                403 if exc.forbidden_address else 429 if exc.locked else 401, str(exc)
            ) from None
        response.set_cookie(
            cfg.cookie_name, token, httponly=True, secure=cfg.require_https, samesite="strict",
            max_age=int(auth.config.session_max.total_seconds()), path="/",
        )  # fmt: skip
        record("login", user=session.user, ip=ip)
        return {
            "authenticated": True,
            "user": session.user,
            "csrf": session.csrf,
            "mode": plane.current_mode().value,
        }

    @app.post("/api/logout")
    async def logout(request: Request, session: Session = Depends(writer)) -> dict[str, bool]:
        auth.logout(request.cookies.get(cfg.cookie_name))
        record("logout", user=session.user)
        return {"ok": True}

    @app.get("/api/session")
    async def session_info(request: Request) -> dict[str, Any]:
        session = auth.authenticate(
            request.cookies.get(cfg.cookie_name), client_ip(request), clock()
        )
        if session is None:
            return {"authenticated": False, "setup_needed": not auth.has_users()}
        return {
            "authenticated": True,
            "user": session.user,
            "csrf": session.csrf,
            "mode": plane.current_mode().value,
        }

    def run(call: Callable[[], Any]) -> Any:
        try:
            return call()
        except FeatureUnavailableError as exc:
            raise HTTPException(501, str(exc)) from None
        except ControlError as exc:
            raise HTTPException(400, str(exc)) from None

    async def arun(call: Callable[[], Awaitable[Any]]) -> Any:
        try:
            return await call()
        except FeatureUnavailableError as exc:
            raise HTTPException(501, str(exc)) from None
        except ControlError as exc:
            raise HTTPException(400, str(exc)) from None

    # ------------------------------------------------------------------ reads
    @app.get("/metrics", include_in_schema=False)
    async def metrics(request: Request) -> Response:
        token = cfg.metrics_token
        sent = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if token is None or not sent or not secrets.compare_digest(sent.encode(), token.encode()):
            raise HTTPException(404, "not found")  # disabled, or not for you: the same answer
        return Response(await render_metrics(plane), media_type=METRICS_TYPE.split(";")[0])

    @app.get("/api/status")
    async def status(_: Session = Depends(current)) -> Any:
        return jsonable(run(plane.status))

    @app.get("/api/pnl")
    async def pnl(_: Session = Depends(current)) -> Any:
        return jsonable(await arun(plane.pnl))

    @app.get("/api/positions")
    async def positions(_: Session = Depends(current)) -> Any:
        return jsonable(run(plane.positions))

    @app.get("/api/risk")
    async def risk(_: Session = Depends(current)) -> Any:
        return jsonable(await arun(plane.risk))

    @app.get("/api/overview")
    async def overview(_: Session = Depends(current)) -> Any:
        """Everything the page polls, in one request (status, P&L, positions, risk, recent alerts).
        One call every few seconds instead of six keeps a phone and a laptop well inside the rate limit."""
        parts: dict[str, Any] = {}

        async def collect(name: str, read: Callable[[], Any]) -> None:
            try:
                value = read()
                parts[name] = jsonable(await value if inspect.isawaitable(value) else value)
            except FeatureUnavailableError as exc:
                parts[name] = {"unavailable": str(exc)}
            except ControlError as exc:
                parts[name] = {"unavailable": str(exc)}

        for name, read in (
            ("status", plane.status),
            ("pnl", plane.pnl),
            ("positions", plane.positions),
            ("risk", plane.risk),
            ("alerts", plane.alerts),
        ):
            await collect(name, read)
        return parts

    # ------------------------------------------------------------------ connecting a broker (Task 8, Phase 4.2)
    def need_connector() -> BrokerConnector:
        if connector is None:
            raise HTTPException(
                501,
                "Connecting a broker from this page isn't available here. Use `bot setup` on the computer the bot runs on.",
            )
        return connector

    @app.get("/api/brokers/catalog")
    async def broker_catalog(_: Session = Depends(current)) -> Any:
        return need_connector().catalog()

    @app.get("/api/public-ip")
    async def public_ip(_: Session = Depends(current)) -> Any:
        """This computer's public address, for the static-IP step. Asks an outside service only when the customer presses the button."""
        return {"ip": await need_connector().public_ip()}

    @app.post("/api/brokers/test")
    async def broker_test(body: BrokerTestBody, s: Session = Depends(writer)) -> Any:
        """Check a broker's details without saving anything. Needs a fresh authenticator code."""
        conn = need_connector()
        run(lambda: plane.confirm_code(s.user, body.code))
        try:
            result = await conn.test(
                user=s.user,
                adapter=body.adapter,
                label=body.label,
                live=body.live,
                credentials=body.credentials,
            )
        except ConnectError as exc:
            raise HTTPException(400, str(exc)) from None
        record(
            "broker_test", user=s.user, adapter=body.adapter, live=body.live, ok=result["ok"]
        )  # never the details
        return result

    @app.post("/api/brokers/connect")
    async def broker_connect(body: BrokerConnectBody, s: Session = Depends(writer)) -> Any:
        """Save a connection that just passed its test: details to the keychain or secrets file, the broker into config.yaml."""
        conn = need_connector()
        try:
            result = conn.save(
                user=s.user,
                pending=body.pending,
                instruments=body.instruments,
                owner_attested=body.owner_attested,
            )
        except ConnectError as exc:
            raise HTTPException(400, str(exc)) from None
        record("broker_saved", user=s.user, label=result["label"])
        return result

    @app.get("/api/guide/status")
    async def guide_status(_: Session = Depends(current)) -> Any:
        return helper.ai_status()

    @app.post("/api/guide/ask")
    async def guide_ask(body: GuideBody, s: Session = Depends(writer)) -> Any:
        """Ask the guide (Task 8). It explains and never acts: advice and commands are refused, and every AI answer is checked
        against the facts it was given. Needs the CSRF token so a stray page can't spend the AI allowance."""
        try:
            reply = await helper.answer(
                body.question, kind=body.kind, event_seq=body.event_seq, lang=body.lang
            )
        except ControlError as exc:
            raise HTTPException(400, str(exc)) from None
        return jsonable(asdict(reply))

    @app.get("/api/profiles")
    async def profiles(_: Session = Depends(current)) -> Any:
        """The three built-in risk profiles (read only), for the lessons and the profile picker."""
        keys = (
            "risk_per_trade_pct",
            "max_daily_loss_pct",
            "max_weekly_loss_pct",
            "max_drawdown_pct",
            "max_open_positions",
        )
        out = {}
        for name in ("conservative", "balanced", "aggressive"):
            limits = profile_limits(name)
            out[name] = {k: getattr(limits, k) for k in keys}
        return jsonable(out)

    @app.get("/api/activity")
    async def activity(
        limit: int = 40,
        category: str | None = None,
        include_hidden: bool = False,
        before_seq: int | None = None,
        _: Session = Depends(current),
    ) -> Any:
        """What happened, in plain sentences (Task 8). Read only."""
        return jsonable(
            run(
                lambda: plane.activity(
                    limit=limit,
                    category=category,
                    include_hidden=include_hidden,
                    before_seq=before_seq,
                )
            )
        )

    @app.get("/api/me/preferences")
    async def my_preferences(s: Session = Depends(current)) -> Any:
        return prefs.get(s.user).model_dump()

    @app.post("/api/me/preferences")
    async def set_my_preferences(body: dict[str, Any], s: Session = Depends(writer)) -> Any:
        """Display choices only (mode of the interface, theme, language, privacy, guide). Never a trading setting."""
        try:
            return prefs.update(s.user, body).model_dump()
        except ValueError as exc:
            raise HTTPException(
                400, "not a display preference: " + str(exc).splitlines()[0]
            ) from None

    @app.get("/api/strategies")
    async def strategies(_: Session = Depends(current)) -> Any:
        return jsonable(run(plane.strategy_views))

    @app.get("/api/journal")
    async def journal(
        event_type: str | None = None,
        since_seq: int = 0,
        limit: int = 100,
        _: Session = Depends(current),
    ) -> Any:
        return jsonable(
            run(
                lambda: plane.journal_events(
                    event_type=event_type, since_seq=since_seq, limit=limit
                )
            )
        )

    @app.get("/api/allocation")
    async def allocation(_: Session = Depends(current)) -> Any:
        return jsonable(run(plane.allocation))

    @app.get("/api/reconciliation")
    async def reconciliation(_: Session = Depends(current)) -> Any:
        return jsonable(run(plane.reconciliation))

    @app.get("/api/candidates")
    async def candidates(_: Session = Depends(current)) -> Any:
        return jsonable(run(plane.candidates))

    @app.get("/api/alerts")
    async def alerts(_: Session = Depends(current)) -> Any:
        return jsonable(run(plane.alerts))

    @app.get("/api/alert-rules")
    async def alert_rules(_: Session = Depends(current)) -> Any:
        return jsonable(run(plane.alert_rules))

    @app.get("/api/report/{period}")
    async def report(period: str, _: Session = Depends(current)) -> Any:
        if period not in PERIODS:
            raise HTTPException(404, "unknown report")
        return {"text": (await build_report(plane, period)).as_text()}

    @app.get("/api/report/{period}/pdf")
    async def report_pdf(period: str, s: Session = Depends(current)) -> Any:
        if period not in PERIODS:
            raise HTTPException(404, "unknown report")
        path = await arun(lambda: write_report_pdf(plane, period, by=s.user, source=source()))
        return FileResponse(path, media_type="application/pdf", filename=path.name)

    @app.get("/api/exports")
    async def exports(_: Session = Depends(current)) -> Any:
        try:
            return plane.export_kinds()
        except FeatureUnavailableError:
            return []

    # ------------------------------------------------------------------ writes
    def source() -> str:
        return "dashboard"

    @app.post("/api/pause")
    async def pause(body: StrategyBody, s: Session = Depends(writer)) -> dict[str, bool]:
        run(lambda: plane.pause(body.strategy_id, by=s.user, source=source()))
        return {"ok": True}

    @app.post("/api/resume")
    async def resume(body: StrategyBody, s: Session = Depends(writer)) -> dict[str, bool]:
        run(lambda: plane.resume(body.strategy_id, by=s.user, source=source()))
        return {"ok": True}

    @app.post("/api/freeze")
    async def freeze(body: ReasonBody, s: Session = Depends(writer)) -> Any:
        report = await arun(lambda: plane.freeze(by=s.user, source=source(), reason=body.reason))
        return {"state": report.state.value, "cancelled": report.cancelled, "errors": report.errors}

    @app.post("/api/flatten")
    async def flatten(body: ReasonBody, s: Session = Depends(writer)) -> Any:
        report = await arun(lambda: plane.flatten(by=s.user, source=source(), reason=body.reason))
        return {
            "state": report.state.value,
            "submitted": report.submitted,
            "pending": report.pending,
            "errors": report.errors,
        }

    @app.post("/api/kill")
    async def kill(body: KillBody, s: Session = Depends(writer)) -> Any:
        """Freeze or flatten one account, one broker or everything; the answer has one row per account."""
        act = plane.freeze_scope if body.action == "freeze" else plane.flatten_scope
        report = await arun(
            lambda: act(body.scope, body.target, by=s.user, source=source(), reason=body.reason)
        )
        return jsonable(report)

    @app.post("/api/rearm/scope")
    async def rearm_scope(body: RearmScopeBody, s: Session = Depends(writer)) -> dict[str, bool]:
        return {
            "ok": run(
                lambda: plane.rearm_scope(
                    body.scope, body.target, user=s.user, code=body.code, source=source()
                )
            )
        }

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
    async def hamza_backtest(s: Session = Depends(writer)) -> dict[str, bool]:
        desk = need_desk()

        async def start() -> None:
            desk.start_backtest(by=s.user, source=source())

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

    @app.post("/api/hamza/brain")
    async def hamza_brain(body: BrainBody, s: Session = Depends(writer)) -> dict[str, bool]:
        run(lambda: need_desk().set_brain(body.brain, by=s.user, source=source()))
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

    @app.post("/api/rearm/kill-switch")
    async def rearm(body: CodeBody, s: Session = Depends(writer)) -> dict[str, bool]:
        return {
            "ok": run(lambda: plane.rearm_kill_switch(user=s.user, code=body.code, source=source()))
        }

    @app.post("/api/rearm/drawdown")
    async def rearm_drawdown(body: DrawdownBody, s: Session = Depends(writer)) -> dict[str, bool]:
        hwm = Money(amount=_decimal(body.equity, "equity"), currency=body.currency.upper())
        return {
            "ok": run(
                lambda: plane.rearm_drawdown(
                    user=s.user, code=body.code, source=source(), new_high_water_mark=hwm
                )
            )
        }

    @app.post("/api/mode")
    async def mode(body: ModeBody, s: Session = Depends(writer)) -> Any:
        result = await arun(
            lambda: plane.switch_mode(
                body.target, user=s.user, code=body.code, source=source(),
                confirm_open_positions=body.confirm_open_positions, flatten=body.flatten,
            )
        )  # fmt: skip
        return {"previous": result.previous.value, "current": result.current.value, "flattened": result.flattened,
                "preflight_required": result.preflight_required, "message": result.message}  # fmt: skip

    @app.post("/api/start")
    async def start(s: Session = Depends(writer)) -> dict[str, bool]:
        await arun(lambda: plane.start_trading(by=s.user, source=source()))
        return {"ok": True}

    @app.post("/api/stop")
    async def stop(s: Session = Depends(writer)) -> dict[str, bool]:
        await arun(lambda: plane.stop_trading(by=s.user, source=source()))
        return {"ok": True}

    @app.post("/api/preflight")
    async def preflight(s: Session = Depends(writer)) -> Any:
        report = await arun(lambda: plane.run_preflight(by=s.user, source=source()))
        return {
            "passed": report.passed,
            "text": report.as_text(),
            "checks": describe_preflight(report.results),
        }

    @app.post("/api/close-position")
    async def close_position(body: CloseBody, s: Session = Depends(writer)) -> dict[str, bool]:
        fraction = _decimal(body.fraction, "fraction")
        ok = await arun(
            lambda: plane.close_position(
                body.adapter, body.instrument_key, by=s.user, source=source(), fraction=fraction
            )
        )
        return {"ok": ok}

    @app.post("/api/candidates/{candidate_id}/approve")
    async def approve(candidate_id: str, body: CodeBody, s: Session = Depends(writer)) -> Any:
        return jsonable(
            run(
                lambda: plane.approve_candidate(
                    candidate_id, user=s.user, code=body.code, source=source()
                )
            )
        )

    @app.post("/api/candidates/{candidate_id}/reject")
    async def reject(candidate_id: str, body: RejectBody, s: Session = Depends(writer)) -> Any:
        return jsonable(
            run(
                lambda: plane.reject_candidate(
                    candidate_id, by=s.user, source=source(), reason=body.reason
                )
            )
        )

    @app.post("/api/strategies/{strategy_id}/rollback")
    async def rollback(strategy_id: str, s: Session = Depends(writer)) -> dict[str, str]:
        return {
            "version": run(lambda: plane.rollback_strategy(strategy_id, by=s.user, source=source()))
        }

    @app.post("/api/reconciliation/resolve")
    async def resolve(body: ResolveBody, s: Session = Depends(writer)) -> dict[str, bool]:
        clean = await arun(
            lambda: plane.resolve_reconciliation(
                body.adapter, body.instrument_key, by=s.user, source=source()
            )
        )
        return {"clean": clean}

    @app.post("/api/backtest")
    async def backtest(body: BacktestBody, s: Session = Depends(writer)) -> Any:
        return jsonable(
            await arun(lambda: plane.run_backtest(body.strategy_id, by=s.user, source=source()))
        )

    @app.post("/api/export")
    async def export(body: ExportBody, s: Session = Depends(writer)) -> Response:
        data = run(lambda: plane.export(body.kind, body.fmt, by=s.user, source=source()))
        media = "text/csv" if body.fmt == "csv" else "application/json"
        return Response(
            data,
            media_type=media,
            headers={"Content-Disposition": f'attachment; filename="{body.kind}.{body.fmt}"'},
        )

    @app.post("/api/limits")
    async def limits(body: LimitsBody, s: Session = Depends(writer)) -> Any:
        saved = run(
            lambda: plane.set_limits(
                user=s.user,
                code=body.code,
                source=source(),
                profile=body.profile,
                overrides=body.overrides,
            )
        )
        return jsonable(saved.model_dump(mode="json"))

    @app.post("/api/ramp/acknowledge")
    async def ramp(body: RampBody, s: Session = Depends(writer)) -> dict[str, bool]:
        run(
            lambda: plane.acknowledge_ramp_disable(
                user=s.user, code=body.code, source=source(), text=body.text
            )
        )
        return {"ok": True}

    @app.post("/api/alert-rules")
    async def add_alert(body: AlertBody, s: Session = Depends(writer)) -> Any:
        threshold = _decimal(body.threshold, "threshold")
        return jsonable(
            run(
                lambda: plane.set_alert(
                    body.kind, threshold, body.instrument_key, by=s.user, source=source()
                )
            )
        )

    @app.post("/api/ask")
    async def ask(body: QuestionBody, s: Session = Depends(writer)) -> dict[str, str]:
        return {"answer": await arun(lambda: plane.ask(body.question, user=s.user))}

    @app.post("/api/command")
    async def command(body: TextBody, s: Session = Depends(writer)) -> dict[str, Any]:
        reply = await arun(lambda: plane.command(body.text, user=s.user))
        return {"text": reply.text, "confirm_token": reply.pending.token if reply.pending else None}

    @app.post("/api/command/confirm")
    async def confirm(body: TokenBody, s: Session = Depends(writer)) -> dict[str, str]:
        return {"text": await arun(lambda: plane.confirm_command(body.token, user=s.user))}

    return app


# ---------------------------------------------------------------------------------- serving
def serve(
    app: FastAPI,
    *,
    host: str = "127.0.0.1",
    port: int = 8443,
    certfile: Path | None = None,
    keyfile: Path | None = None,
    allow_insecure_loopback: bool = False,
) -> None:
    """Run the dashboard.  Without a certificate it refuses to listen, except on loopback when explicitly allowed (development)."""
    import uvicorn  # noqa: PLC0415

    loopback = host in ("127.0.0.1", "::1", "localhost")
    if certfile is None or keyfile is None:
        if not (allow_insecure_loopback and loopback):
            raise RuntimeError(
                "the dashboard needs HTTPS: pass a certificate and key, or use bot.interfaces.tls.ensure_self_signed_certificate()"
            )
        uvicorn.run(app, host=host, port=port, log_level="warning")
        return
    uvicorn.run(
        app,
        host=host,
        port=port,
        ssl_certfile=str(certfile),
        ssl_keyfile=str(keyfile),
        log_level="warning",
    )
