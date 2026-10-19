"""Per-user display preferences and the combined overview (Task 8, Phase 3).

The core promise: Easy, Standard and Pro change how much the page shows, never what the bot does. A mode switch must not
touch a limit, a strategy, the trading mode or the kill switch."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from bot.interfaces.preferences import Preferences, PreferencesStore
from bot.interfaces.service import ControlPlane
from tests.interfaces.test_dashboard import Site, build


def _fingerprint(site: Site, plane: ControlPlane) -> tuple[str, str, str, str, int]:
    limits_file = plane.system.limits_source.path  # the signed risk_limits.yaml
    assert limits_file.exists()
    risk = site.client.get("/api/risk").json()
    status = site.client.get("/api/status").json()
    return (
        hashlib.sha256(limits_file.read_bytes()).hexdigest(),
        json.dumps(risk, sort_keys=True),
        status["mode"],
        status["kill_switch"],
        plane.journal.count_events(),  # not even an audit entry: nothing about trading happened
    )


def test_new_users_start_in_easy_with_calm_defaults(plane: ControlPlane, tmp_path: Path) -> None:
    site = build(plane, tmp_path)
    try:
        assert site.login().status_code == 200
        prefs = site.client.get("/api/me/preferences").json()
        assert prefs["ui_mode"] == "easy" and prefs["theme"] == "system" and prefs["sound"] is False
        assert prefs["guide_visible"] is True and all(prefs["notifications"].values())
    finally:
        site.client.close()


def test_a_mode_switch_never_changes_a_limit_or_any_trading_state(
    plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path)
    try:
        assert site.login().status_code == 200
        before = _fingerprint(site, plane)
        for mode in ("standard", "pro", "easy", "pro", "standard"):
            res = site.post("/api/me/preferences", {"ui_mode": mode})
            assert res.status_code == 200 and res.json()["ui_mode"] == mode
            assert _fingerprint(site, plane) == before
    finally:
        site.client.close()


def test_preferences_refuse_anything_that_is_not_a_display_choice(
    plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path)
    try:
        assert site.login().status_code == 200
        for bad in (
            {"risk_profile": "aggressive"},
            {"mode": "live"},
            {"ui_mode": "expert"},
            {"max_daily_loss": 9},
        ):
            res = site.post("/api/me/preferences", bad)
            assert res.status_code == 400, bad
        assert site.client.get("/api/me/preferences").json()["ui_mode"] == "easy"
    finally:
        site.client.close()


def test_preferences_need_a_session_and_the_csrf_token(plane: ControlPlane, tmp_path: Path) -> None:
    site = build(plane, tmp_path)
    try:
        assert site.client.get("/api/me/preferences").status_code == 401
        assert site.login().status_code == 200
        res = site.client.post("/api/me/preferences", json={"ui_mode": "pro"})  # no CSRF header
        assert res.status_code in (401, 403)
    finally:
        site.client.close()


def test_preferences_are_per_user_and_survive_a_restart(tmp_path: Path) -> None:
    store = PreferencesStore(tmp_path)
    store.update("ana", {"ui_mode": "pro", "theme": "dark"})
    store.update("ben", {"privacy_default": True})
    again = PreferencesStore(tmp_path)
    assert again.get("ana").ui_mode == "pro" and again.get("ana").theme == "dark"
    assert again.get("ben").ui_mode == "easy" and again.get("ben").privacy_default is True
    assert oct(store.path.stat().st_mode & 0o777) == "0o600"


def test_a_damaged_preferences_file_falls_back_to_defaults(tmp_path: Path) -> None:
    store = PreferencesStore(tmp_path)
    store.path.write_text("{not json", encoding="utf-8")
    assert store.get("ana") == Preferences()


def test_the_overview_carries_everything_the_page_polls_in_one_request(
    plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path)
    try:
        assert site.login().status_code == 200
        data = site.client.get("/api/overview").json()
        assert set(data) == {"status", "pnl", "positions", "risk", "alerts"}
        assert data["status"]["mode"] == "paper"
        brokers = data["status"]["brokers"]
        assert brokers and all(
            b["state"] in {"connected", "reconnecting", "login_needed", "new_orders_paused"}
            for b in brokers
        )
    finally:
        site.client.close()
