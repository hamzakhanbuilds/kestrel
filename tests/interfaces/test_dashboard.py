"""The dashboard over HTTP: HTTPS only, session + CSRF, 2FA for dangerous actions, the kill switch from the page."""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from bot.core.enums import Mode
from bot.interfaces.auth import AuthConfig, AuthService, CredentialStore, MemoryTotpSecrets
from bot.interfaces.dashboard import (
    DashboardConfig,
    create_dashboard,
    serve,
)
from bot.interfaces.service import ControlPlane
from bot.interfaces.tls import ensure_self_signed_certificate
from bot.risk.switch_state import KillSwitchState
from bot.risk.twofactor import totp_at
from tests.oms.rig import ADAPTER, Rig

PASSWORD = "correct horse battery"
BASE = "https://testserver"


class Site:
    def __init__(
        self,
        plane: ControlPlane,
        auth: AuthService,
        secrets_: MemoryTotpSecrets,
        client: TestClient,
    ) -> None:
        self.plane, self.auth, self.secrets, self.client = plane, auth, secrets_, client
        self.csrf = ""

    def code(self) -> str:
        """A fresh single-use code: the control plane's clock moves on 31 s every time one is needed."""
        self.plane.clock.advance(timedelta(seconds=31))  # type: ignore[attr-defined]
        secret = self.secrets.get("owner")
        assert secret is not None
        return totp_at(secret, self.plane.clock.now())

    def login(self, **over: Any) -> Any:
        body = {"user": "owner", "password": PASSWORD, "code": self.code()} | over
        res = self.client.post("/api/login", json=body)
        if res.status_code == 200:
            self.csrf = res.json()["csrf"]
        return res

    def post(self, path: str, body: Any = None, **kw: Any) -> Any:
        return self.client.post(
            path, json=body if body is not None else {}, headers={"X-CSRF-Token": self.csrf}, **kw
        )


def build(
    plane: ControlPlane,
    tmp_path: Path,
    *,
    allowlist: tuple[str, ...] = (),
    client_addr: str = "203.0.113.7",
    brain_setup: Any = None,
    **dash: Any,
) -> Site:
    secrets_ = MemoryTotpSecrets()
    auth = AuthService(
        CredentialStore(tmp_path / "auth"),
        secrets_,
        config=AuthConfig(ip_allowlist=allowlist, max_failures=3),
    )
    auth.enroll("owner", PASSWORD)
    plane.authorizer = auth.totp  # the same 2FA guards the page's login and its dangerous actions
    plane.modes._auth = auth.totp  # noqa: SLF001
    plane.clock.advance(timedelta(seconds=31))  # type: ignore[attr-defined]
    secret = secrets_.get("owner")
    assert secret is not None
    auth.confirm_enrollment("owner", totp_at(secret, plane.clock.now()), plane.clock.now())
    app = create_dashboard(plane, auth, config=DashboardConfig(**dash), brain_setup=brain_setup)
    return Site(plane, auth, secrets_, TestClient(app, base_url=BASE, client=(client_addr, 5000)))


@pytest.fixture
def site(plane: ControlPlane, tmp_path: Path) -> Iterator[Site]:
    s = build(plane, tmp_path)
    yield s
    s.client.close()


@pytest.fixture
def authed(site: Site) -> Site:
    assert site.login().status_code == 200
    return site


# ------------------------------------------------------------------------- transport and headers
def test_pages_are_served_with_strict_security_headers(site: Site) -> None:
    res = site.client.get("/")
    assert (
        res.status_code == 200
        and "Sign in" in res.text
        and "equity" not in res.text.lower().replace("equity and p", "")
    )
    csp = res.headers["content-security-policy"]
    assert (
        "script-src 'self'" in csp and "'unsafe-inline'" not in csp and "default-src 'none'" in csp
    )
    assert (
        res.headers["x-frame-options"] == "DENY"
        and res.headers["x-content-type-options"] == "nosniff"
    )
    assert (
        "max-age" in res.headers["strict-transport-security"]
        and res.headers["referrer-policy"] == "no-referrer"
    )
    assert site.client.get("/static/app.js").headers["content-type"].startswith("text/javascript")
    assert site.client.get("/static/style.css").status_code == 200
    assert (
        site.client.get("/static/nope.js").status_code == 404
        and site.client.get("/static/index.html").status_code == 404
    )
    assert site.client.get("/healthz").json() == {"ok": True}
    assert "no-store" in site.client.get("/api/session").headers["cache-control"]


def test_plain_http_is_refused_unless_explicitly_allowed(
    plane: ControlPlane, tmp_path: Path
) -> None:
    s = build(plane, tmp_path)
    res = TestClient(s.client.app, base_url="http://testserver").get("/")  # type: ignore[arg-type]
    assert res.status_code == 400 and "HTTPS" in res.json()["detail"]
    relaxed = build(plane, tmp_path / "x", require_https=False)
    assert TestClient(relaxed.client.app, base_url="http://testserver").get("/").status_code == 200  # type: ignore[arg-type]


def test_the_static_front_end_never_writes_data_as_markup() -> None:
    js = (Path(__file__).resolve().parents[2] / "bot/interfaces/static/app.js").read_text()
    html = (Path(__file__).resolve().parents[2] / "bot/interfaces/static/index.html").read_text()
    assert (
        "innerHTML" not in js
        and "eval(" not in js
        and "document.write" not in js
        and "insertAdjacentHTML" not in js
    )
    assert (
        "<script>" not in html and 'style="' not in html and "onclick=" not in html
    )  # nothing inline: the CSP forbids it
    assert "http://" not in js and "https://" not in html  # no external resources


@pytest.mark.parametrize(
    "name",
    [
        "components.js",
        "shell.js",
        "easy.js",
        "app.js",
        "glossary.js",
        "safety.js",
        "connect.js",
        "ask.js",
        "gate.js",
        "moments.js",
        "i18n.js",
        "accounts.js",
    ],
)
def test_the_component_modules_never_write_data_as_markup(name: str) -> None:
    js = (Path(__file__).resolve().parents[2] / "bot/interfaces/static" / name).read_text()
    assert "innerHTML" not in js and "outerHTML" not in js and "insertAdjacentHTML" not in js
    assert "eval(" not in js and "document.write" not in js and "new Function" not in js
    # the SVG namespace is an identifier, never fetched; nothing else may point off the page
    assert js.replace('"http://www.w3.org/2000/svg"', "").count("http") == 0


def test_the_removed_gallery_is_gone(site: Site) -> None:
    for path in ("/design", "/static/design.js", "/static/design.html", "/static/lessons.json"):
        assert site.client.get(path).status_code == 404, path


def test_the_ip_allowlist_blocks_everything_for_other_addresses(
    plane: ControlPlane, tmp_path: Path
) -> None:
    blocked = build(plane, tmp_path, allowlist=("198.51.100.0/24",), client_addr="203.0.113.7")
    for path in ("/", "/static/app.js", "/healthz", "/api/session"):
        assert blocked.client.get(path).status_code == 403
    assert (
        blocked.client.post(
            "/api/login", json={"user": "owner", "password": PASSWORD, "code": "123456"}
        ).status_code
        == 403
    )
    allowed = build(
        plane, tmp_path / "ok", allowlist=("198.51.100.0/24",), client_addr="198.51.100.20"
    )
    assert allowed.client.get("/").status_code == 200 and allowed.login().status_code == 200


# ------------------------------------------------------------------------- login and sessions
def test_login_sets_a_locked_down_cookie_and_gives_a_csrf_token(site: Site) -> None:
    res = site.login()
    assert res.status_code == 200 and res.json()["authenticated"] and res.json()["mode"] == "paper"
    cookie = res.headers["set-cookie"].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=strict" in cookie
    info = site.client.get("/api/session").json()
    assert info["authenticated"] and info["user"] == "owner" and info["csrf"] == res.json()["csrf"]


def test_failures_are_generic_then_lock_out_and_everything_needs_a_session(site: Site) -> None:
    assert site.client.get("/api/status").status_code == 401
    assert site.client.get("/api/session").json()["authenticated"] is False
    for _ in range(3):
        res = site.login(password="wrong password!!")
        assert res.status_code == 401 and res.json()["detail"] == "invalid credentials"
    locked = site.login()
    assert locked.status_code == 429 and "too many" in locked.json()["detail"]
    events = site.plane.journal_events(event_type="system", limit=200)
    assert any(e["payload"].get("auth") == "login_failed" for e in events)
    assert "wrong password!!" not in json.dumps(events, default=str)  # passwords are never logged


def test_logout_ends_the_session(authed: Site) -> None:
    assert authed.client.get("/api/status").status_code == 200
    assert authed.post("/api/logout").status_code == 200
    assert authed.client.get("/api/status").status_code == 401


def test_a_session_expires_when_idle(authed: Site) -> None:
    authed.plane.clock.advance(timedelta(minutes=16))  # type: ignore[attr-defined]
    assert authed.client.get("/api/status").status_code == 401


# ------------------------------------------------------------------------- CSRF
def test_writes_need_the_csrf_token_and_a_matching_origin(authed: Site) -> None:
    body = {"strategy_id": "trend_following"}
    assert authed.client.post("/api/pause", json=body).status_code == 403
    assert (
        authed.client.post("/api/pause", json=body, headers={"X-CSRF-Token": "wrong"}).status_code
        == 403
    )
    cross = authed.client.post(
        "/api/pause",
        json=body,
        headers={"X-CSRF-Token": authed.csrf, "Origin": "https://evil.example"},
    )
    assert cross.status_code == 403
    assert not authed.plane.switchboard.is_paused("trend_following")
    same = authed.client.post(
        "/api/pause",
        json=body,
        headers={"X-CSRF-Token": authed.csrf, "Origin": "https://testserver"},
    )
    assert same.status_code == 200 and authed.plane.switchboard.is_paused("trend_following")


def test_unknown_fields_and_oversized_bodies_are_rejected(authed: Site) -> None:
    assert (
        authed.post("/api/pause", {"strategy_id": "trend_following", "sudo": True}).status_code
        == 422
    )
    huge = authed.client.post(
        "/api/pause",
        content=b"x" * 70_000,
        headers={"X-CSRF-Token": authed.csrf, "content-type": "application/json"},
    )
    assert huge.status_code == 413


# ------------------------------------------------------------------------- the pages' data
async def test_status_pnl_positions_risk_and_journal_endpoints(rig: Rig, authed: Site) -> None:
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    status = authed.client.get("/api/status").json()
    assert (
        status["mode"] == "paper"
        and status["kill_switch"] == "armed"
        and status["open_positions"] == 1
    )
    assert [s["strategy_id"] for s in status["strategies"]] == ["trend_following", "mean_reversion"]
    positions = authed.client.get("/api/positions").json()
    assert positions[0]["instrument_key"] == "XNAS:AAPL" and positions[0]["stop_price"] is not None
    assert authed.client.get("/api/pnl").json()["currency"] == "USD"
    risk = authed.client.get("/api/risk").json()
    assert risk["limits"]["profile"] == "balanced" and risk["breakers"]["daily_halt"] is False
    assert authed.client.get("/api/journal?limit=5").json()
    assert authed.client.get("/api/journal?event_type=bogus").status_code == 400
    assert authed.client.get("/api/reconciliation").json() == {}
    assert authed.client.get("/api/alerts").status_code == 200
    assert authed.client.get("/api/strategies").status_code == 200


def test_unconfigured_features_answer_501_not_500(authed: Site) -> None:
    for path in ("/api/candidates", "/api/allocation"):
        res = authed.client.get(path)
        assert res.status_code == 501 and "not configured" in res.json()["detail"]
    assert authed.client.get("/api/exports").json() == []
    assert authed.post("/api/backtest", {"strategy_id": "trend_following"}).status_code == 501
    assert authed.post("/api/export", {"kind": "audit", "fmt": "csv"}).status_code == 501
    assert authed.post("/api/preflight").status_code == 501
    assert authed.post("/api/ask", {"question": "hi"}).status_code == 501
    assert authed.post("/api/start").status_code == 501


def test_an_unexpected_error_never_leaks_internals(
    authed: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom() -> object:
        raise RuntimeError("secret internal detail /Users/x/keys")

    monkeypatch.setattr(authed.plane, "status", boom)
    res = authed.client.get("/api/status")
    assert res.status_code == 500 and res.json() == {"detail": "internal error"}


# ------------------------------------------------------------------------- the kill switch from the page
async def test_flatten_and_freeze_from_the_dashboard_need_no_code(rig: Rig, authed: Site) -> None:
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    res = authed.post("/api/flatten", {"reason": "dashboard test"})
    assert res.status_code == 200 and res.json()["state"] in ("flattened", "flatten_incomplete")
    assert authed.plane.kill.state is KillSwitchState.FLATTENED and rig.position() == 0
    events = authed.plane.journal_events(event_type="system", limit=200)
    assert any(
        e["payload"].get("control") == "flatten"
        and e["payload"]["source"] == "dashboard"
        and e["payload"]["by"] == "owner"
        for e in events
    )


async def test_rearm_needs_a_fresh_code_and_pauses_wait_for_it(rig: Rig, authed: Site) -> None:
    await authed.plane.freeze(by="owner", source="cli")
    assert authed.post("/api/rearm/kill-switch", {"code": "000000"}).json() == {"ok": False}
    assert authed.plane.kill.state is KillSwitchState.FROZEN
    assert authed.post("/api/rearm/kill-switch", {"code": authed.code()}).json() == {"ok": True}
    assert authed.plane.kill.state is KillSwitchState.ARMED


def test_dangerous_actions_need_a_code_in_the_request(authed: Site) -> None:
    res = authed.post("/api/mode", {"target": "live", "code": "000000"})
    assert res.status_code == 400 and "2FA" in res.json()["detail"]
    ok = authed.post("/api/mode", {"target": "live", "code": authed.code()})
    assert (
        ok.status_code == 200 and ok.json()["current"] == "live" and ok.json()["preflight_required"]
    )
    assert authed.plane.current_mode() is Mode.LIVE
    bad_target = authed.post("/api/mode", {"target": "shadow", "code": authed.code()})
    assert bad_target.status_code == 400 and "not an operating mode" in bad_target.json()["detail"]
    assert (
        authed.post("/api/limits", {"profile": "conservative", "code": "000000"}).status_code == 400
    )
    saved = authed.post("/api/limits", {"profile": "conservative", "code": authed.code()})
    assert saved.status_code == 200 and saved.json()["profile"] == "conservative"
    over = authed.post(
        "/api/limits", {"code": authed.code(), "overrides": {"risk_per_trade_pct": "9"}}
    )
    assert over.status_code == 400 and "not saved" in over.json()["detail"]
    assert (
        authed.post("/api/ramp/acknowledge", {"code": authed.code(), "text": "yes"}).status_code
        == 400
    )
    assert authed.post("/api/candidates/x/approve", {"code": "000000"}).status_code in (400, 501)


async def test_close_position_and_alert_rules_and_reconciliation(rig: Rig, authed: Site) -> None:
    await rig.start()
    await rig.manager.submit(rig.approve(), adapter=ADAPTER)
    assert (
        authed.post(
            "/api/close-position",
            {"adapter": ADAPTER, "instrument_key": "XNAS:AAPL", "fraction": "abc"},
        ).status_code
        == 400
    )
    assert (
        authed.post(
            "/api/close-position",
            {"adapter": ADAPTER, "instrument_key": "XNAS:AAPL", "fraction": "2"},
        ).status_code
        == 400
    )
    assert authed.post(
        "/api/close-position",
        {"adapter": ADAPTER, "instrument_key": "XNAS:AAPL", "fraction": "0.5"},
    ).json() == {"ok": True}
    rule = authed.post("/api/alert-rules", {"kind": "drawdown_pct", "threshold": "5"})
    assert rule.status_code == 200 and rule.json()["kind"] == "drawdown_pct"
    assert (
        authed.post("/api/alert-rules", {"kind": "drawdown_pct", "threshold": "NaN"}).status_code
        == 400
    )
    assert authed.client.get("/api/alert-rules").json()[0]["threshold"] == "5"
    assert (
        authed.post(
            "/api/reconciliation/resolve", {"adapter": "nope", "instrument_key": "XNAS:AAPL"}
        ).status_code
        == 400
    )
    assert authed.post("/api/strategies/trend_following/rollback").status_code == 501


# ------------------------------------------------------------------------- serving
def test_a_self_signed_certificate_is_created_once_with_a_private_key(tmp_path: Path) -> None:
    cert, key = ensure_self_signed_certificate(tmp_path / "tls")
    assert cert.read_bytes().startswith(b"-----BEGIN CERTIFICATE-----") and (
        sys.platform == "win32" or key.stat().st_mode & 0o077 == 0
    )
    assert ensure_self_signed_certificate(tmp_path / "tls") == (cert, key)
    assert cert.read_bytes() == cert.read_bytes()


def test_serve_refuses_to_listen_without_https_except_on_loopback_in_development(
    site: Site,
) -> None:
    app = site.client.app
    with pytest.raises(RuntimeError, match="HTTPS"):
        serve(app, host="0.0.0.0", allow_insecure_loopback=True)  # type: ignore[arg-type]  # noqa: S104
    with pytest.raises(RuntimeError, match="HTTPS"):
        serve(app, host="127.0.0.1")  # type: ignore[arg-type]
    assert D(1) == 1


async def test_reports_are_served_as_text_and_as_pdf_files(
    rig: Rig, authed: Site, tmp_path: Path
) -> None:
    for period in ("daily", "weekly", "monthly"):
        assert "report" in authed.client.get(f"/api/report/{period}").json()["text"].lower()
    assert authed.client.get("/api/report/yearly").status_code == 404
    assert (
        authed.client.get("/api/report/daily/pdf").status_code == 501
    )  # no reports folder configured
    authed.plane.reports_dir = tmp_path / "reports"
    res = authed.client.get("/api/report/monthly/pdf")
    assert res.status_code == 200 and res.headers["content-type"] == "application/pdf"
    assert res.content.startswith(b"%PDF-")
    assert authed.client.get("/api/report/yearly/pdf").status_code == 404
    authed.client.cookies.clear()
    assert authed.client.get("/api/report/monthly/pdf").status_code == 401  # a session is required


# ------------------------------------------------------------------ request rate limiter (G-19)
def test_the_dashboard_returns_429_when_the_rate_limit_is_exceeded(
    plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=2)
    try:
        assert site.client.get("/api/session").status_code == 200
        assert site.client.get("/api/session").status_code == 200
        assert site.client.get("/api/session").status_code == 429  # a stranger's third: refused
        for _ in range(20):  # the screens' own files are never counted: a screen needs every one
            assert site.client.get("/static/tokens.css").status_code == 200
    finally:
        site.client.close()


def test_a_refused_navigation_is_a_page_that_retries_never_raw_text(
    plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=1)
    try:
        site.client.get("/api/session")
        res = site.client.get("/api/session", headers={"accept": "text/html"})
        assert res.status_code == 429 and res.headers["content-type"].startswith("text/html")
        assert 'http-equiv="refresh"' in res.text and "rate limit" not in res.text
    finally:
        site.client.close()


def test_using_the_screens_never_runs_into_the_limit(authed: Site) -> None:
    for _ in range(40):  # far more than a minute of the desk and the dashboard side by side
        for path in ("/hamza", "/static/tokens.css", "/static/logo.svg", "/static/hamza.js"):
            assert authed.client.get(path).status_code == 200
        for path in ("/api/session", "/api/overview", "/api/pnl", "/api/activity"):
            assert authed.client.get(path).status_code == 200


def test_stop_and_rearm_get_through_when_everything_else_is_used_up(authed: Site) -> None:
    for _ in range(100):
        authed.post("/api/preflight")
    assert authed.post("/api/preflight").status_code == 429
    stop = {"scope": "all", "action": "freeze", "reason": "test"}
    assert authed.post("/api/kill", stop).status_code == 200
    assert authed.post("/api/rearm/kill-switch", {"code": authed.code()}).status_code == 200


def test_rearm_code_guesses_stay_limited(authed: Site) -> None:
    answers = [
        authed.post("/api/rearm/kill-switch", {"code": "000000"}).status_code for _ in range(11)
    ]
    assert answers[-1] == 429 and 429 not in answers[:10]


def test_a_stranger_cannot_use_up_the_stop_button(authed: Site) -> None:
    owner = authed.client.cookies.get("bot_session")
    authed.client.cookies.clear()
    for _ in range(100):
        authed.post("/api/kill", {"scope": "all", "action": "freeze", "reason": "test"})
    authed.client.cookies.set("bot_session", owner)
    stop = {"scope": "all", "action": "freeze", "reason": "test"}
    assert authed.post("/api/kill", stop).status_code == 200


def test_a_zero_requests_per_minute_disables_the_rate_limit(
    plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    try:
        for _ in range(5):
            assert site.client.get("/").status_code == 200
    finally:
        site.client.close()


# ------------------------------------------------------------------ white-label branding (G-20)
def test_the_product_name_from_the_license_branding_is_the_app_title(
    plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path, product_name="Acme Algo Desk")
    try:
        assert site.client.app.title == "Acme Algo Desk"  # type: ignore[attr-defined]
    finally:
        site.client.close()


def test_the_page_carries_the_product_name_and_the_brand_files_are_served(
    plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path, product_name="Acme <Algo> Desk")
    try:
        page = site.client.get("/").text
        assert "<title>Acme &lt;Algo&gt; Desk</title>" in page and "{{product_name}}" not in page
        assert "<Algo>" not in page  # the name is escaped, never written as markup
        for name, kind in (
            ("logo.svg", "image/svg+xml"),
            ("favicon.svg", "image/svg+xml"),
            ("mascot.png", "image/png"),
        ):
            res = site.client.get(f"/static/{name}")
            assert res.status_code == 200 and res.headers["content-type"].startswith(kind)
    finally:
        site.client.close()


def test_the_default_product_name_is_kestrel(plane: ControlPlane, tmp_path: Path) -> None:
    site = build(plane, tmp_path)
    try:
        assert "<title>Kestrel</title>" in site.client.get("/").text
        manifest = site.client.get("/manifest.webmanifest").json()
        assert manifest["name"] == "Kestrel" and manifest["theme_color"] == "#10202B"
    finally:
        site.client.close()


# ------------------------------------------------------------------ Prometheus metrics (G-01)
def _metrics_site(plane: ControlPlane, tmp_path: Path, token: str | None) -> Site:
    return build(plane, tmp_path, metrics_token=token)


def test_metrics_are_off_without_a_token_and_need_the_right_one(
    plane: ControlPlane, tmp_path: Path
) -> None:
    off = _metrics_site(plane, tmp_path / "a", None)
    assert off.client.get("/metrics", headers={"Authorization": "Bearer x"}).status_code == 404
    on = _metrics_site(plane, tmp_path / "b", "s3cret-token")
    try:
        assert on.client.get("/metrics").status_code == 404
        assert (
            on.client.get("/metrics", headers={"Authorization": "Bearer nope"}).status_code == 404
        )
        ok = on.client.get("/metrics", headers={"Authorization": "Bearer s3cret-token"})
        assert ok.status_code == 200 and ok.headers["content-type"].startswith("text/plain")
    finally:
        off.client.close()
        on.client.close()


def test_metrics_text_is_well_formed_and_carries_no_secrets(
    plane: ControlPlane, tmp_path: Path
) -> None:
    site = _metrics_site(plane, tmp_path, "s3cret-token")
    try:
        body = site.client.get("/metrics", headers={"Authorization": "Bearer s3cret-token"}).text
    finally:
        site.client.close()
    assert "bot_trading_active " in body and 'bot_kill_switch{state="' in body
    assert 'bot_halt{kind="daily"} 0' in body and "bot_open_positions 0" in body
    assert "s3cret-token" not in body
    for line in body.splitlines():
        assert line.startswith("#") or len(line.rsplit(" ", 1)) == 2  # name{labels} value


# ------------------------------------------------------------------ installable phone app (PWA)
def _png_size(data: bytes) -> tuple[int, int]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n", "not a PNG"
    return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")


def test_the_dashboard_is_an_installable_app_on_android_and_ios(site: Site) -> None:
    import json  # noqa: PLC0415

    res = site.client.get("/manifest.webmanifest")  # public: it holds no account data
    assert res.status_code == 200 and res.headers["content-type"].startswith(
        "application/manifest+json"
    )
    manifest = json.loads(res.text)
    assert manifest["display"] == "standalone" and manifest["start_url"] == "/"
    assert manifest["name"] and manifest["short_name"] and manifest["scope"] == "/"
    sizes = {}
    for icon in manifest["icons"]:
        png = site.client.get(icon["src"])
        assert png.status_code == 200 and png.headers["content-type"] == "image/png"
        sizes[icon["sizes"], icon.get("purpose", "any")] = _png_size(png.content)
    assert sizes["192x192", "any"] == (192, 192) and sizes["512x512", "any"] == (512, 512)
    assert sizes["512x512", "maskable"] == (512, 512)  # Android adaptive icons
    index = site.client.get("/").text
    assert 'rel="manifest"' in index and 'rel="apple-touch-icon"' in index  # iOS reads these
    apple = site.client.get("/static/apple-touch-icon.png")
    assert _png_size(apple.content) == (180, 180)


def test_the_security_policy_allows_only_a_same_origin_manifest(site: Site) -> None:
    csp = site.client.get("/").headers["content-security-policy"]
    assert "manifest-src 'self'" in csp and "default-src 'none'" in csp
    assert "'unsafe-inline'" not in csp and "'unsafe-eval'" not in csp
    assert "worker-src" not in csp or "worker-src 'self'" in csp


def test_the_service_worker_never_touches_the_api_or_a_money_screen(site: Site) -> None:
    """A stale kill-switch state or P&L from a cache would be dangerous: only the static shell is ever cached."""
    res = site.client.get("/sw.js")
    assert res.status_code == 200 and res.headers["content-type"].startswith("text/javascript")
    assert "no-cache" in res.headers["cache-control"]
    source = res.text
    assert 'startsWith("/api/")' in source  # API calls are never intercepted
    assert 'request.method !== "GET"' in source  # nor is any write
    assert "cache.put" not in source.replace(
        "shell.put", ""
    )  # only the named shell cache is written
    assert (
        "/api" not in source.split("SHELL = [")[1].split("]")[0]
    )  # and the shell list holds no API path
    assert "serviceWorker.register" in site.client.get("/static/app.js").text


def test_bug_054_money_and_prices_are_rounded_for_display(site: Site) -> None:
    """The dashboard printed raw decimals ("24924.0949334427574342418322 9"): every money, price and quantity
    cell now goes through a display formatter (the stored values stay exact)."""
    js = site.client.get("/static/app.js").text
    for raw in (
        "p.equity +",
        '["Realized today", p.realized_today]',
        'el("td", {}, p.avg_price)',
        'el("td", {}, p.mark_price)',
        'el("td", {}, p.unrealized_pnl)',
        'el("td", {}, p.quantity)',
    ):
        assert raw not in js, raw
    for formatted in (
        "money(p.equity)",
        "money(p.realized_today)",
        "price(p.avg_price)",
        "price(p.mark_price)",
        "money(p.unrealized_pnl)",
        "qty(p.quantity)",
        "price(p.stop_price)",
    ):
        assert formatted in js, formatted


def test_every_script_and_stylesheet_the_pages_load_is_actually_served(site: Site) -> None:
    """A module that the server doesn't list answers 404 and silently stops the whole page from starting."""
    import re

    static = Path(__file__).resolve().parents[2] / "bot/interfaces/static"
    wanted: set[str] = set()
    for page in ("index.html", "offline.html"):
        text = (static / page).read_text(encoding="utf-8")
        wanted |= set(re.findall(r'(?:src|href)="/static/([\w.-]+)"', text))
    for module in static.glob("*.js"):
        wanted |= set(re.findall(r'from "/static/([\w.-]+)"', module.read_text(encoding="utf-8")))
        wanted |= set(re.findall(r'fetch\("/static/([\w.-]+)"', module.read_text(encoding="utf-8")))
    assert wanted, "nothing found: the pattern needs updating"
    for name in sorted(wanted):
        assert site.client.get(f"/static/{name}").status_code == 200, (
            f"/static/{name} is loaded by the pages but not served"
        )


def test_static_files_are_compressed_and_revalidated_but_api_answers_never_are(site: Site) -> None:
    gz = site.client.get("/static/components.js", headers={"Accept-Encoding": "gzip"})
    plain = site.client.get("/static/components.js", headers={"Accept-Encoding": "identity"})
    assert gz.headers["content-encoding"] == "gzip" and "content-encoding" not in plain.headers
    assert gz.text == plain.text and gz.headers["vary"] == "Accept-Encoding"
    tag = gz.headers["etag"]
    again = site.client.get(
        "/static/components.js", headers={"If-None-Match": tag, "Accept-Encoding": "gzip"}
    )
    assert again.status_code == 304 and again.content == b""
    assert (
        site.client.get("/static/components.js", headers={"If-None-Match": '"stale"'}).status_code
        == 200
    )
    assert (
        "content-encoding"
        not in site.client.get("/static/icon-192.png", headers={"Accept-Encoding": "gzip"}).headers
    )  # PNGs already small
    assert site.login().status_code == 200
    for path in ("/api/session", "/api/overview", "/api/activity", "/api/me/preferences"):
        res = site.client.get(path, headers={"Accept-Encoding": "gzip"})
        assert "content-encoding" not in res.headers, f"{path} must not be compressed (BREACH)"
    index = site.client.get("/", headers={"Accept-Encoding": "gzip"})
    assert index.headers["content-encoding"] == "gzip" and "Kestrel" in index.text
