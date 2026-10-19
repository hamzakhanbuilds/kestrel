"""Phase 6 in a real browser: the Gate shows real decisions (moving only when motion is welcome), the guide never speaks over a
warning and can be hidden, set-up steps (and only those) get a calm acknowledgement, and sounds are off unless turned on."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from bot.core.journal import EventType, NewEvent
from bot.interfaces.preferences import PreferencesStore
from bot.interfaces.service import ControlPlane
from tests.interfaces.browser import Browser, needs_chrome, serve
from tests.interfaces.test_dashboard import Site, build
from tests.interfaces.test_ui_shell import choose_mode, sign_in

STATIC = Path(__file__).resolve().parents[2] / "bot/interfaces/static"
pytestmark = needs_chrome


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    b = Browser()
    yield b
    b.close()


def decide(plane: ControlPlane, approved: bool, symbol: str = "AAPL") -> int:
    reason = "approved" if approved else f"{symbol} exposure would be 16.14% of equity (limit 15%)"
    stored = plane.journal.append(NewEvent(event_type=EventType.RISK_DECISION, entity_type="decision", payload={
        "decision": {"approved": approved, "kind": "entry", "reason": reason, "rejected_by": None if approved else "exposure", "fault": False,
                     "orders": [{"quantity": "10"}] if approved else []},
        "inputs": {"request": {"side": "BUY", "instrument": {"symbol": symbol}}}, "checks": [], "sizing": {},
    }))  # fmt: skip
    return stored.seq


def site_for(plane: ControlPlane, tmp_path: Path) -> Site:
    return build(plane, tmp_path, require_https=False, requests_per_minute=0)


# ------------------------------------------------------------------ the Gate
def test_the_gate_shows_recent_decisions_at_rest_then_moves_new_ones(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    decide(plane, True, "MSFT")
    decide(plane, False, "TSLA")
    site = site_for(plane, tmp_path)
    with serve(site.client.app) as url:
        sign_in(browser, site, url)
        browser.media(scheme="light", reduced_motion=False)
        browser.js("location.hash = '#/gate'")
        browser.wait(
            "document.querySelector('#gate-pass-list .k-gate-item') && document.querySelector('#gate-stop-list .k-gate-item')"
        )
        assert (
            browser.js("document.querySelectorAll('.gate-traveller').length") == 0
        )  # the first picture is the recent past, at rest
        assert "Stopped at the gate: TSLA exposure would be 16.14%" in browser.js(
            "document.getElementById('gate-stop-list').textContent"
        )
        assert (
            browser.js("document.getElementById('gate-summary').textContent")
            == "1 passed, 1 stopped at the gate."
        )
        decide(plane, False, "NVDA")
        browser.wait(
            "document.querySelector('.gate-traveller')", timeout=8
        )  # a new decision travels to the gate
        browser.wait(
            "document.querySelectorAll('#gate-stop-list .k-gate-item').length === 2", timeout=8
        )
        assert "NVDA" in browser.js(
            "document.getElementById('gate-stop-list').firstElementChild.textContent"
        )
        assert (
            browser.js("document.getElementById('gate-summary').textContent")
            == "1 passed, 2 stopped at the gate."
        )
        assert "Stopped at the gate" in browser.js(
            "document.getElementById('gate-live').textContent"
        )  # announced to a screen reader
        found = browser.probe()
        assert (
            found["lowContrast"] == []
            and found["smallTargets"] == []
            and found["unnamedControls"] == []
        ), found
        assert browser.errors == []
    site.client.close()


def test_with_reduced_motion_nothing_travels_and_the_picture_still_updates(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = site_for(plane, tmp_path)
    with serve(site.client.app) as url:
        sign_in(browser, site, url)
        browser.media(scheme="light", reduced_motion=True)
        browser.js("location.hash = '#/gate'")
        browser.wait("document.getElementById('gate-inner')")
        decide(plane, True, "AAPL")
        browser.wait(
            "document.querySelectorAll('#gate-pass-list .k-gate-item').length === 1", timeout=8
        )
        assert browser.js("document.querySelectorAll('.gate-traveller').length") == 0
        assert (
            browser.js(
                "document.getAnimations().filter(a => a.effect && a.effect.target && a.effect.target.classList.contains('gate-traveller')).length"
            )
            == 0
        )
    site.client.close()


def test_the_gate_says_what_it_is_and_shows_both_outcomes_the_same_way(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = site_for(plane, tmp_path)
    with serve(site.client.app) as url:
        sign_in(browser, site, url)
        browser.js("location.hash = '#/gate'")
        browser.wait("document.getElementById('gate-inner')")
        text = browser.js("document.querySelector('.gate-card').textContent")
        assert "meets the gate first" in text and "whichever way they go" in text
        assert browser.js("document.getElementById('gate-bar').getAttribute('role')") == "img"
    site.client.close()


# ------------------------------------------------------------------ the guide
def test_the_guide_gives_a_tip_in_easy_only_and_can_be_hidden_and_brought_back(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = site_for(plane, tmp_path)
    with serve(site.client.app) as url:
        sign_in(browser, site, url)
        browser.wait("document.querySelector('#easy-home .k-guide')")
        assert "start-up check" in browser.js(
            "document.querySelector('#easy-home .k-guide').textContent"
        ) or "broker" in browser.js("document.querySelector('#easy-home .k-guide').textContent")
        choose_mode(browser, "standard")
        assert (
            browser.js("document.querySelectorAll('#app .k-guide').length") == 0
        )  # gone in Standard
        choose_mode(browser, "easy")
        browser.js("document.querySelector('#easy-home .k-guide-hide').click()")
        browser.wait("!document.querySelector('#easy-home .k-guide')")
        assert PreferencesStore(tmp_path / "auth").get("owner").guide_visible is False
    site.client.close()


def test_the_guide_never_speaks_over_a_warning(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = site_for(plane, tmp_path)
    with serve(site.client.app) as url:
        sign_in(browser, site, url)
        browser.wait("document.querySelector('#easy-home .k-guide')")
        import asyncio

        asyncio.run(plane.freeze(by="owner", source="dashboard", reason="test"))
        browser.wait("document.querySelector('#easy-home .k-status-stopped')", timeout=10)
        assert browser.js("document.querySelectorAll('#easy-home .k-guide').length") == 0
    site.client.close()


def test_the_mascot_blinks_but_not_when_motion_is_reduced(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = site_for(plane, tmp_path)
    with serve(site.client.app) as url:
        sign_in(browser, site, url)
        browser.media(scheme="light", reduced_motion=False)
        browser.wait("document.querySelector('#easy-home .k-mascot')")
        assert (
            browser.js(
                "getComputedStyle(document.querySelector('#easy-home .m-lid')).animationName"
            )
            == "k-blink"
        )
        browser.media(scheme="light", reduced_motion=True)
        assert (
            browser.js(
                "getComputedStyle(document.querySelector('#easy-home .m-lid')).animationName"
            )
            == "none"
        )
    site.client.close()


# ------------------------------------------------------------------ milestones, never results
def test_only_set_up_and_learning_steps_are_ever_celebrated() -> None:
    moments = (STATIC / "moments.js").read_text(encoding="utf-8")
    kinds = set(re.findall(r"(\w+): \"", moments.split("MILESTONES = {")[1].split("};")[0]))
    assert kinds == {"broker", "check", "lesson"}
    callers = {
        f.name
        for f in STATIC.glob("*.js")
        if re.search(r"celebrate\(\"", f.read_text(encoding="utf-8"))
    }
    assert callers == {
        "learn.js",
        "connect.js",
        "safety.js",
    }  # the places where a set-up step finishes: no feed, fill or P&L code
    for name in ("app.js", "easy.js", "gate.js", "components.js"):
        assert "celebrate" not in (STATIC / name).read_text(encoding="utf-8"), name


def test_finishing_the_first_lesson_gets_one_calm_acknowledgement_and_the_second_does_not(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = site_for(plane, tmp_path)
    with serve(site.client.app) as url:
        sign_in(browser, site, url)
        for lesson, expect_mascot in (("kill-switch", True), ("margin", False)):
            browser.js(f"location.hash = '#/learn/{lesson}'")
            browser.wait("document.querySelector('#easy-learn .lesson-title')")
            browser.js("document.querySelectorAll('.k-toast').forEach(t => t.remove())")
            browser.js(
                "[...document.querySelectorAll('#easy-learn .k-btn')].find(b => b.textContent === 'Mark as done').click()"
            )
            browser.wait("document.querySelector('.k-toast')")
            toast = browser.js("document.querySelector('.k-toast').textContent")
            assert (("Nice and steady" in toast) is expect_mascot) and bool(
                browser.js("!!document.querySelector('.k-toast .k-mascot')")
            ) is expect_mascot
    site.client.close()


# ------------------------------------------------------------------ quiet sounds, off unless asked for
SPY = "window.__audio = 0; const A = window.AudioContext; window.AudioContext = function () { window.__audio++; return new A(); };"


def test_sounds_are_off_by_default_and_play_only_when_switched_on(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = site_for(plane, tmp_path)
    with serve(site.client.app) as url:
        browser.call("Page.addScriptToEvaluateOnNewDocument", source=SPY)
        sign_in(browser, site, url)
        assert PreferencesStore(tmp_path / "auth").get("owner").sound is False
        browser.wait("document.querySelector('#easy-home .setup-card')")
        browser.js(
            "new Promise(r => setTimeout(r, 6000))"
        )  # let the first activity load settle, so only later events count
        plane.journal.append(
            NewEvent(event_type=EventType.ALERT, payload={"message": "broker connection lost"})
        )
        browser.js("new Promise(r => setTimeout(r, 6500))")
        assert browser.js("window.__audio") == 0  # off: silent
        PreferencesStore(tmp_path / "auth").update("owner", {"sound": True})
        sign_in(browser, site, url)
        browser.js("new Promise(r => setTimeout(r, 6000))")
        plane.journal.append(
            NewEvent(event_type=EventType.KILL_SWITCH, payload={"message": "frozen"})
        )
        browser.wait("window.__audio >= 1", timeout=12)
    site.client.close()
