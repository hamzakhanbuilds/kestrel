"""First-run sign-up on the dashboard: only before any account, only from the bot's own computer."""

from __future__ import annotations

import base64
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from bot.interfaces.auth import AuthService, CredentialStore, MemoryTotpSecrets
from bot.interfaces.dashboard import create_dashboard
from bot.interfaces.service import ControlPlane
from bot.risk.twofactor import totp_at

LOCAL = "https://127.0.0.1:8443"
NEW = {"user": "owner", "password": "a long enough passphrase"}


class Fresh:
    def __init__(self, plane: ControlPlane, tmp_path: Path, peer: str, base: str) -> None:
        self.plane, self.secrets = plane, MemoryTotpSecrets()
        self.auth = AuthService(CredentialStore(tmp_path / "auth"), self.secrets)
        app = create_dashboard(plane, self.auth)
        self.client = TestClient(app, base_url=base, client=(peer, 5000))

    def code(self) -> str:
        secret = self.secrets.get("owner")
        assert secret is not None
        return totp_at(secret, self.plane.clock.now())

    def post(self, path: str, body: dict[str, str], **headers: str) -> Any:
        return self.client.post(path, json=body, headers=headers)


@pytest.fixture
def fresh(plane: ControlPlane, tmp_path: Path) -> Fresh:
    return Fresh(plane, tmp_path, "127.0.0.1", LOCAL)


def test_create_an_account_and_be_signed_in(fresh: Fresh) -> None:
    assert fresh.client.get("/api/session").json() == {
        "authenticated": False,
        "setup_needed": True,
        "setup_here": True,
    }
    started = fresh.post("/api/signup", NEW).json()
    assert started["uri"].startswith("otpauth://totp/")
    assert base64.b64decode(started["qr"].split(",", 1)[1]).startswith(b"<?xml")
    assert not fresh.auth.has_users()  # nothing counts until a code is typed
    done = fresh.post("/api/signup/confirm", {"user": "owner", "code": fresh.code()})
    assert done.status_code == 200 and done.json()["csrf"]
    assert fresh.client.get("/api/session").json()["authenticated"] is True
    fresh.plane.clock.advance(timedelta(seconds=31))  # type: ignore[attr-defined]
    login = fresh.post("/api/login", {**NEW, "code": fresh.code()})
    assert login.status_code == 200


def test_only_the_first_account_can_be_created(fresh: Fresh) -> None:
    fresh.post("/api/signup", NEW)
    fresh.post("/api/signup/confirm", {"user": "owner", "code": fresh.code()})
    second = fresh.post("/api/signup", {"user": "intruder", "password": NEW["password"]})
    assert second.status_code == 409


@pytest.mark.parametrize(
    ("peer", "base", "headers"),
    [
        ("203.0.113.7", LOCAL, {}),  # someone on the network
        ("127.0.0.1", LOCAL, {"X-Forwarded-For": "100.64.0.2"}),  # tailscale serve, a tunnel
        ("127.0.0.1", "https://mac.tail1234.ts.net", {}),  # a raw forward, or DNS rebinding
        (
            "127.0.0.1",
            LOCAL,
            {"Origin": "https://evil.example"},
        ),  # a web page in the owner's browser
    ],
)
def test_nobody_elsewhere_can_claim_the_bot(
    plane: ControlPlane, tmp_path: Path, peer: str, base: str, headers: dict[str, str]
) -> None:
    site = Fresh(plane, tmp_path, peer, base)
    assert site.post("/api/signup", NEW, **headers).status_code == 403
    assert (
        site.post("/api/signup/confirm", {"user": "owner", "code": "0"}, **headers).status_code
        == 403
    )
    assert site.secrets.get("owner") is None


def test_weak_passwords_are_refused_and_wrong_codes_lock_out(fresh: Fresh) -> None:
    assert fresh.post("/api/signup", {"user": "owner", "password": "short"}).status_code == 400
    fresh.post("/api/signup", NEW)
    wrong = {"user": "owner", "code": "abcdef"}
    codes = [fresh.post("/api/signup/confirm", wrong).status_code for _ in range(6)]
    assert codes[:5] == [400] * 5 and codes[5] == 429
    assert not fresh.auth.has_users()
