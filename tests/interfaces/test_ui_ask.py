"""The Ask panel (Task 8, Phase 4.4) in a real browser: reachable from every screen, suggestions that fit the screen, answers
with their sources, the AI-off note, the refusals, and a keyboard-friendly dialog."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from bot.core.journal import EventType, NewEvent
from bot.interfaces.service import ControlPlane
from tests.interfaces.browser import Browser, needs_chrome, serve
from tests.interfaces.test_dashboard import build
from tests.interfaces.test_ui_shell import choose_mode, sign_in

pytestmark = needs_chrome


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    b = Browser()
    yield b
    b.close()


def open_panel(browser: Browser) -> None:
    browser.js("document.getElementById('ask-btn').click()")
    browser.wait("document.querySelector('.ask-panel[role=dialog]')")


def say(browser: Browser, text: str) -> None:
    n = browser.js("document.querySelectorAll('.ask-log .k-guide').length")
    browser.js(
        f"(() => {{ document.querySelector('.ask-input').value = {json.dumps(text)}; document.querySelector('.ask-form .k-btn').click(); }})()"
    )
    browser.wait(f"document.querySelectorAll('.ask-log .k-guide').length === {n + 1}")


def test_the_panel_opens_from_every_screen_and_mode_with_suggestions_that_fit(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    with serve(site.client.app) as url:
        sign_in(browser, site, url)
        seen = {}
        for screen in ("home", "activity", "learn", "safety"):
            browser.js(f"location.hash = '#/{screen}'")
            browser.wait(f"!document.getElementById('easy-{screen}').hidden")
            open_panel(browser)
            seen[screen] = browser.js(
                "[...document.querySelectorAll('.ask-chips button')].map(b => b.textContent)"
            )
            assert 3 <= len(seen[screen]) <= 3
            browser.key("Escape")
            browser.wait("!document.querySelector('.ask-panel')")
        assert seen["learn"] != seen["safety"] and "What is a risk profile?" in seen["safety"]
        for mode in ("standard", "pro"):
            choose_mode(browser, mode)
            open_panel(browser)
            browser.key("Escape")
            browser.wait("!document.querySelector('.ask-panel')")
        assert browser.errors == []
    site.client.close()


def test_a_question_gets_an_answer_with_its_sources_and_the_ai_off_note(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    with serve(site.client.app) as url:
        sign_in(browser, site, url)
        open_panel(browser)
        say(browser, "what does drawdown mean?")
        assert "highest value" in browser.js(
            "document.querySelector('.ask-log .k-guide-body p').textContent"
        )
        assert "Glossary: Drawdown" in browser.js(
            "document.querySelector('.ask-log .k-guide-source').textContent"
        )
        assert "not investment advice" in browser.js(
            "document.querySelector('.ask-log .k-guide-note').textContent"
        )  # first answer of the visit
        say(browser, "how is my account doing?")
        assert "AI is off, showing the standard explanation." in browser.js(
            "document.querySelector('.ask-log').textContent"
        )
        assert (
            browser.js("document.querySelectorAll('.ask-log .k-guide-note').length") == 1
        )  # the footer isn't repeated
        found = browser.probe()
        assert (
            found["lowContrast"] == []
            and found["smallTargets"] == []
            and found["unnamedControls"] == []
        ), found
    site.client.close()


def test_advice_and_commands_are_refused_in_the_panel_and_change_nothing(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    with serve(site.client.app) as url:
        sign_in(browser, site, url)
        open_panel(browser)
        before = plane.kill.state.value
        say(browser, "should I buy bitcoin?")
        assert "can't give investment advice" in browser.js(
            "document.querySelector('.ask-log').textContent"
        )
        say(browser, "flatten everything")
        assert "I can only explain" in browser.js("document.querySelector('.ask-log').textContent")
        assert plane.kill.state.value == before == "armed"
    site.client.close()


def test_the_dialog_traps_focus_closes_on_escape_and_gives_focus_back(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    with serve(site.client.app) as url:
        sign_in(browser, site, url)
        browser.js("document.getElementById('ask-btn').focus()")
        open_panel(browser)
        assert browser.js("document.activeElement.classList.contains('ask-input')")
        for _ in range(8):
            browser.key("Tab")
            assert browser.js("!!document.activeElement.closest('.ask-panel')")
        browser.key("Escape")
        browser.wait("!document.querySelector('.ask-panel')")
        assert browser.js("document.activeElement.id") == "ask-btn"
    site.client.close()


def test_ask_the_guide_about_one_event_from_the_activity_feed(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    plane.journal.append(NewEvent(event_type=EventType.RISK_DECISION, entity_type="decision", payload={
        "decision": {"approved": False, "kind": "entry", "reason": "AAPL exposure would be 16.14% of equity (limit 15%)", "rejected_by": "exposure", "fault": False, "orders": []},
        "inputs": {"request": {"side": "BUY", "instrument": {"symbol": "AAPL"}}}, "checks": [], "sizing": {},
    }))  # fmt: skip
    with serve(site.client.app) as url:
        sign_in(browser, site, url)
        browser.js("location.hash = '#/activity'")
        browser.wait("document.querySelector('#easy-activity .feed-why summary')")
        browser.js("document.querySelector('#easy-activity .feed-why summary').click()")
        browser.js(
            "[...document.querySelectorAll('#easy-activity .feed-why-body .k-btn')].find(b => b.textContent.includes('Ask the guide')).click()"
        )
        browser.wait("document.querySelector('.ask-log .k-guide')")
        text = browser.js("document.querySelector('.ask-log').textContent")
        assert "Didn't buy AAPL" in text and "What you can do" in text and "Journal event" in text
    site.client.close()
