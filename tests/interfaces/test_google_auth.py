"""Sign in with Google, against a stand-in for Google's token endpoint (no network)."""

from __future__ import annotations

import base64
import json
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from bot.core.config import DashboardSettings
from bot.core.secrets import Secret
from bot.interfaces.auth import AuthError, AuthService, CredentialStore, MemoryTotpSecrets
from bot.interfaces.dashboard import DashboardConfig, create_dashboard
from bot.interfaces.google_auth import CALLBACK_PATH, START_PATH, GoogleSignIn, challenge_of
from bot.risk.switch_state import KillSwitchState
from bot.risk.twofactor import totp_at
from tests.interfaces.test_dashboard import PASSWORD

CLIENT = "123.apps.googleusercontent.com"
URL = "https://mac.tail1234.ts.net:8444"
EMAIL = "owner@gmail.com"
VERIFIER = "v" * 64


class Google:
    """Answers the token exchange with whatever ``claims`` says."""

    def __init__(self) -> None:
        self.claims: dict[str, Any] = {}
        self.forms: list[dict[str, str]] = []
        self.status = 200

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.forms.append({k: v[0] for k, v in parse_qs(request.content.decode()).items()})
        body = base64.urlsafe_b64encode(json.dumps(self.claims).encode()).decode().rstrip("=")
        return httpx.Response(self.status, json={"id_token": f"e30.{body}.sig"})


class Site:
    def __init__(self, plane_: Any, tmp_path: Any, *, configured: bool = True) -> None:
        self.plane, self.google = plane_, Google()
        self.secrets = MemoryTotpSecrets()
        self.auth = AuthService(CredentialStore(tmp_path / "auth"), self.secrets)
        self.auth.enroll("owner", PASSWORD)
        self.auth.confirm_enrollment("owner", self.code(), plane_.clock.now())
        plane_.authorizer = self.auth.totp  # the real 2FA guards the dangerous actions
        plane_.modes._auth = self.auth.totp  # noqa: SLF001
        signin = GoogleSignIn(
            CLIENT, Secret("client-secret-value"), URL, transport=httpx.MockTransport(self.google)
        )
        self.app = create_dashboard(
            plane_,
            self.auth,
            config=DashboardConfig(requests_per_minute=0),
            google=signin if configured else None,
        )
        self.client = self.browser()

    def browser(self) -> TestClient:
        return TestClient(
            self.app, base_url=URL, client=("100.64.0.2", 5000), follow_redirects=False
        )

    def code(self) -> str:
        self.plane.clock.advance(timedelta(seconds=31))
        secret = self.secrets.get("owner")
        assert secret is not None
        return totp_at(secret, self.plane.clock.now())

    def link(self, email: str = EMAIL) -> None:
        self.auth.link_google("owner", email, self.code(), self.plane.clock.now())

    def start(self, **params: str) -> str:
        """Go to the start address and have "Google" prepare a good token; returns the state."""
        res = self.client.get(START_PATH, params=params)
        assert res.status_code == 303
        query = {k: v[0] for k, v in parse_qs(urlsplit(res.headers["location"]).query).items()}
        assert query["redirect_uri"] == URL + CALLBACK_PATH
        assert query["code_challenge_method"] == "S256" and query["scope"] == "openid email"
        self.google.claims = {
            "iss": "https://accounts.google.com",
            "aud": CLIENT,
            "exp": self.plane.clock.now().timestamp() + 3600,
            "nonce": query["nonce"],
            "sub": "1001",
            "email": EMAIL,
            "email_verified": True,
        }
        self.challenge = query["code_challenge"]
        return query["state"]

    def callback(self, state: str) -> httpx.Response:
        return self.client.get(CALLBACK_PATH, params={"code": "auth-code", "state": state})

    def signed_in(self) -> bool:
        return bool(self.client.get("/api/session").json()["authenticated"])


@pytest.fixture
def site(plane: Any, tmp_path: Any) -> Site:
    return Site(plane, tmp_path)


def test_the_linked_account_signs_in_and_is_pinned_to_its_id(site: Site) -> None:
    assert site.client.get("/api/auth/google/status").json() == {"enabled": False}
    site.link("Owner@Gmail.com")
    assert site.client.get("/api/auth/google/status").json() == {"enabled": True}
    res = site.callback(site.start())
    assert res.status_code == 200 and 'url=/"' in res.text
    assert "samesite=strict" in res.headers["set-cookie"].lower()
    assert site.signed_in() and site.client.get("/api/session").json()["user"] == "owner"
    assert challenge_of(site.google.forms[0]["code_verifier"]) == site.challenge
    assert site.google.forms[0]["client_secret"] == "client-secret-value"
    # pinned: the same id still works under a new address, the same address with another id does not
    state = site.start()
    site.google.claims["email"] = "renamed@gmail.com"
    assert site.callback(state).status_code == 200
    state = site.start()
    site.google.claims["sub"] = "2002"
    assert site.callback(state).status_code == 401


@pytest.mark.parametrize(
    "change",
    [
        {"email": "stranger@gmail.com"},
        {"email_verified": False},
        {"email_verified": "true"},
        {"aud": "someone-else"},
        {"iss": "https://evil.example"},
        {"exp": 0},
        {"nonce": "replayed"},
        {"sub": ""},
    ],
)
def test_a_wrong_token_is_refused(site: Site, change: dict[str, Any]) -> None:
    site.link()
    state = site.start()
    site.google.claims |= change
    res = site.callback(state)
    assert res.status_code == 401 and not site.signed_in()
    assert "password" in res.text and "stranger" not in res.text


def test_nobody_gets_in_before_an_account_is_linked(site: Site) -> None:
    assert site.callback(site.start()).status_code == 401 and not site.signed_in()


def test_an_address_google_does_not_run_cannot_be_the_first_sign_in(site: Site) -> None:
    site.link("owner@example.com")
    state = site.start()
    site.google.claims["email"] = "owner@example.com"
    assert site.callback(state).status_code == 401
    state = site.start()
    site.google.claims |= {"email": "owner@example.com", "hd": "example.com"}
    assert site.callback(state).status_code == 200


def test_state_is_single_use_expires_and_belongs_to_one_browser(site: Site) -> None:
    site.link()
    assert site.callback("made-up").status_code == 401
    state = site.start()
    other = site.browser()
    assert other.get(CALLBACK_PATH, params={"code": "c", "state": state}).status_code == 401
    assert site.callback(state).status_code == 401  # used up by the attempt above
    state = site.start()
    site.plane.clock.advance(timedelta(minutes=11))
    assert site.callback(state).status_code == 401
    assert not site.google.forms  # none of these ever reached Google


def test_google_refusing_the_code_signs_nobody_in(site: Site) -> None:
    site.link()
    state = site.start()
    site.google.status = 400
    assert site.callback(state).status_code == 401 and not site.signed_in()


def test_an_app_gets_a_one_time_code_that_needs_its_verifier(site: Site) -> None:
    site.link()
    assert site.client.get(START_PATH, params={"app": "1"}).status_code == 400

    def handoff() -> str:
        res = site.callback(site.start(app="1", challenge=challenge_of(VERIFIER)))
        assert res.status_code == 303 and not site.signed_in()
        target = urlsplit(res.headers["location"])
        assert f"{target.scheme}://{target.netloc}" == "kestrel://signin"
        return parse_qs(target.query)["code"][0]

    webview = site.browser()

    def redeem(code: str, verifier: str) -> int:
        return webview.post(
            "/api/auth/google/app", json={"code": code, "verifier": verifier}
        ).status_code

    code = handoff()
    assert redeem(code, "w" * 64) == 401
    assert redeem(code, VERIFIER) == 401  # one try only
    code = handoff()
    assert redeem(code, VERIFIER) == 200
    assert webview.get("/api/session").json()["authenticated"]
    assert redeem(code, VERIFIER) == 401
    code = handoff()
    site.plane.clock.advance(timedelta(seconds=61))
    assert redeem(code, VERIFIER) == 401


def test_a_google_session_still_needs_the_authenticator_for_dangerous_actions(site: Site) -> None:
    site.link()
    assert site.callback(site.start()).status_code == 200
    csrf = site.client.get("/api/session").json()["csrf"]
    headers = {"X-CSRF-Token": csrf}
    site.client.post("/api/freeze", json={"reason": "test"}, headers=headers)  # no code: only safer
    res = site.client.post("/api/rearm/kill-switch", json={"code": "000000"}, headers=headers)
    assert res.json() != {"ok": True} and site.plane.kill.state is not KillSwitchState.ARMED


def test_linking_needs_a_real_user_and_a_current_code_and_can_be_undone(site: Site) -> None:
    now = site.plane.clock.now()
    with pytest.raises(AuthError):
        site.auth.link_google("owner", EMAIL, "000000", now)
    with pytest.raises(AuthError):
        site.auth.link_google("nobody", EMAIL, "000000", now)
    site.link()
    assert site.auth.unlink_google() and not site.auth.google_linked()
    assert site.callback(site.start()).status_code == 401


def test_without_configuration_there_are_no_google_endpoints(plane: Any, tmp_path: Any) -> None:
    off = Site(plane, tmp_path, configured=False)
    assert off.client.get(START_PATH).status_code == 404
    assert off.client.get("/api/auth/google/status").json() == {"enabled": False}


def test_configuration_is_off_by_default_and_checked_when_on() -> None:
    assert not DashboardSettings().google.enabled
    good = {"enabled": True, "client_id": CLIENT, "public_url": URL}
    assert DashboardSettings(google=good).google.enabled
    for bad in (
        {"client_id": ""},
        {"public_url": "http://mac.tail1234.ts.net"},
        {"public_url": URL + "/x"},
        {"app_redirect": "https://evil.example"},
    ):
        with pytest.raises(ValueError, match=r"dashboard\.google"):
            DashboardSettings(google=good | bad)
