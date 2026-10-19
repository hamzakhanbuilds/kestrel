"""Accessibility (Task 8, Phase 7.2): axe-core over every screen in light and dark at phone and desktop width, a keyboard-only pass,
labelled controls and charts, and status that never rests on colour alone."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from bot.core.journal import EventType, NewEvent
from bot.interfaces.service import ControlPlane
from tests.interfaces.browser import Browser, needs_axe, needs_chrome, serve
from tests.interfaces.test_dashboard import build
from tests.interfaces.test_ui_shell import choose_mode, sign_in

pytestmark = needs_chrome


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    b = Browser()
    yield b
    b.close()


def report(found: list[dict[str, object]]) -> str:
    return json.dumps(found, indent=1)[:2500]


EASY = [
    "#/home",
    "#/activity",
    "#/learn",
    "#/learn/risk-per-trade",
    "#/learn/glossary",
    "#/safety",
    "#/connect",
    "#/connect/alpaca",
    "#/gate",
]


@needs_axe
@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("width", [390, 1440])
def test_axe_finds_nothing_on_any_easy_screen(
    browser: Browser, plane: ControlPlane, tmp_path: Path, width: int, scheme: str
) -> None:
    plane.journal.append(NewEvent(event_type=EventType.RISK_DECISION, entity_type="decision", payload={
        "decision": {"approved": False, "kind": "entry", "reason": "too much", "rejected_by": "exposure", "fault": False, "orders": []},
        "inputs": {"request": {"side": "BUY", "instrument": {"symbol": "AAPL"}}}, "checks": [], "sizing": {},
    }))  # fmt: skip
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    with serve(site.client.app) as url:
        sign_in(browser, site, url, width=width, scheme=scheme)
        browser.wait("document.querySelector('#easy-home .k-status')")
        bad: dict[str, list[dict[str, object]]] = {}
        for route in EASY:
            browser.js(f"location.hash = {json.dumps(route)}")
            browser.js("new Promise(r => setTimeout(r, 500))")
            if route.endswith("alpaca"):
                browser.js(
                    "for (let i = 0; i < 12 && !document.querySelector('#easy-connect .conn-form'); i++) { [...document.querySelectorAll('#easy-connect .step-list .k-btn')].find(b => b.offsetParent)?.click(); }"
                )
            found = browser.axe()
            if found:
                bad[route] = found
        assert not bad, report(bad)  # type: ignore[arg-type]
    site.client.close()


@needs_axe
@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("width", [390, 1440])
@pytest.mark.parametrize("mode", ["standard", "pro"])
def test_axe_finds_nothing_in_standard_and_pro(
    browser: Browser, plane: ControlPlane, tmp_path: Path, mode: str, width: int, scheme: str
) -> None:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    with serve(site.client.app) as url:
        sign_in(browser, site, url, width=width, scheme=scheme)
        choose_mode(browser, mode)
        browser.js("new Promise(r => setTimeout(r, 600))")
        found = browser.axe()
        assert not found, report(found)  # type: ignore[arg-type]
    site.client.close()


@needs_axe
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_axe_finds_nothing_on_sign_in_the_gallery_or_the_sheets(
    browser: Browser, plane: ControlPlane, tmp_path: Path, scheme: str
) -> None:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    with serve(site.client.app) as url:
        browser.errors.clear()
        browser.size(390, 900, mobile=True)
        browser.media(scheme=scheme)
        browser.go(
            url + "/", ready="!document.getElementById('login-card').classList.contains('hidden')"
        )
        found = browser.axe()
        assert not found, "sign-in: " + report(found)  # type: ignore[arg-type]
        browser.go(url + "/design", ready="document.querySelectorAll('.d-section').length === 19")
        found = browser.axe()
        assert not found, "gallery: " + report(found)  # type: ignore[arg-type]
        sign_in(browser, site, url, width=390, scheme=scheme)
        browser.js("document.getElementById('kill-handle').click()")
        browser.wait("document.querySelector('.kill-sheet')")
        browser.js(
            "new Promise(r => setTimeout(r, 700))"
        )  # let the sheet finish fading in: axe must measure the settled colours
        found = browser.axe()
        assert not found, "kill sheet: " + report(found)  # type: ignore[arg-type]
        browser.key("Escape")
        browser.js("document.getElementById('ask-btn').click()")
        browser.wait("document.querySelector('.ask-panel')")
        browser.js(
            "new Promise(r => setTimeout(r, 700))"
        )  # let the sheet finish fading in: axe must measure the settled colours
        found = browser.axe()
        assert not found, "ask panel: " + report(found)  # type: ignore[arg-type]
    site.client.close()


# ------------------------------------------------------------------ keyboard only
def descriptor(browser: Browser) -> dict[str, object]:
    return browser.js("""(() => {
        const e = document.activeElement; if (!e || e === document.body) return null;
        const r = e.getBoundingClientRect(), s = getComputedStyle(e);
        return { id: e.id, tag: e.tagName, text: (e.getAttribute('aria-label') || e.textContent || '').trim().slice(0, 30), visible: r.width > 0 && r.height > 0,
                 outline: s.outlineStyle !== 'none' && parseFloat(s.outlineWidth) > 0, key: e.tagName + '|' + (e.id || e.className || '') + '|' + (e.textContent || '').trim().slice(0, 20) }; })()""")


@needs_chrome
def test_everything_can_be_reached_and_used_with_the_keyboard_alone(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    with serve(site.client.app) as url:
        sign_in(browser, site, url, width=1440)
        browser.wait("document.querySelector('#easy-home .k-status')")
        browser.js("document.activeElement.blur(); window.scrollTo(0, 0)")
        browser.key("Tab")
        first = descriptor(browser)
        assert (
            first and first["text"] == "Skip to content"
        )  # the first stop lets a keyboard user jump past the bar
        browser.key("Enter")
        assert browser.js("document.activeElement.id") == "main"
        browser.js("document.getElementById('banner').querySelector('a.brand').focus()")
        reached: dict[str, dict[str, object]] = {}
        for _ in range(90):
            browser.key("Tab")
            d = descriptor(browser)
            if (
                d is None
            ):  # focus has passed the last control and left for the browser's own controls; the next Tab comes back to the first
                continue
            assert d["visible"], d
            assert d["outline"] or d["tag"] in {"INPUT", "SELECT"}, (
                f"no visible focus indicator on {d}"
            )
            reached[str(d["key"])] = d
        everything = browser.js("""[...document.querySelectorAll('button, a[href], input, select, summary, [tabindex="0"]')]
            .filter(e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e); return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && !e.disabled && e.tabIndex >= 0 && !e.closest('[hidden], .hidden'); })
            .map(e => e.tagName + '|' + (e.id || e.className || '') + '|' + (e.textContent || '').trim().slice(0, 20))""")
        missing = [k for k in everything if k not in reached]
        assert not missing, f"not reachable by keyboard: {missing[:8]}"
    site.client.close()


@needs_chrome
def test_the_kill_switch_works_from_the_keyboard_and_gives_focus_back(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    with serve(site.client.app) as url:
        sign_in(browser, site, url, width=1440)
        browser.js("document.getElementById('kill-btn').focus()")
        browser.key("Enter")
        browser.wait("document.querySelector('.kill-sheet')")
        assert browser.js("!!document.activeElement.closest('.kill-sheet')")
        browser.key("Escape")
        browser.wait("!document.querySelector('.kill-sheet')")
        assert browser.js("document.activeElement.id") == "kill-btn"
    site.client.close()


@needs_chrome
def test_charts_have_a_text_summary_and_state_is_always_a_word(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    with serve(site.client.app) as url:
        sign_in(browser, site, url, width=1440)
        choose_mode(browser, "standard")
        browser.js("(() => { const L = document.getElementById('spark'); })()")
        label = browser.js("document.getElementById('spark').getAttribute('aria-label')")
        assert "Account value trend" in label
        words = browser.js(
            "[...document.querySelectorAll('#gauges .gauge div:first-child')].map(n => n.textContent)"
        )
        assert all(
            any(
                w in t
                for w in (
                    "within the limit",
                    "getting close",
                    "very near the limit",
                    "at the limit",
                )
            )
            for t in words
        )
    site.client.close()
