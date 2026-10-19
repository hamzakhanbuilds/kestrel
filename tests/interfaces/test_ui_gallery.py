"""The component gallery (/design) in a real browser: every component renders in both themes and at phone and desktop width,
with no script errors, no low-contrast text, no small targets, keyboard-operable sheets and tabs, and reduced motion honoured."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from bot.interfaces.auth import AuthService, CredentialStore, MemoryTotpSecrets
from bot.interfaces.dashboard import DashboardConfig, create_dashboard
from bot.interfaces.service import ControlPlane
from tests.interfaces.browser import Browser, needs_chrome, serve

pytestmark = needs_chrome

SECTIONS = 19


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    b = Browser()
    yield b
    b.close()


@pytest.fixture
def base(plane: ControlPlane, tmp_path: Path) -> Iterator[str]:
    auth = AuthService(CredentialStore(tmp_path / "auth"), MemoryTotpSecrets())
    app = create_dashboard(
        plane, auth, config=DashboardConfig(require_https=False, requests_per_minute=0)
    )
    with serve(app) as url:
        yield url


def open_gallery(browser: Browser, base: str, width: int, scheme: str = "light") -> None:
    browser.errors.clear()
    browser.size(width, 900, mobile=width < 700)
    browser.media(scheme=scheme)
    browser.go(
        base + "/design", ready=f"document.querySelectorAll('.d-section').length === {SECTIONS}"
    )


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("width", [390, 768, 1440])
def test_every_component_renders_cleanly(
    browser: Browser, base: str, width: int, scheme: str
) -> None:
    open_gallery(browser, base, width, scheme)
    found = browser.probe()
    assert browser.errors == []
    assert found["lowContrast"] == [], found["lowContrast"]
    assert found["smallTargets"] == [], found["smallTargets"]
    assert found["unnamedControls"] == []
    assert not found["pageOverflowsX"] and found["widerThanViewport"] == []


def test_right_to_left_keeps_the_layout_inside_the_screen(browser: Browser, base: str) -> None:
    open_gallery(browser, base, 390)
    browser.js("document.documentElement.dir = 'rtl'")
    found = browser.probe()
    assert not found["pageOverflowsX"] and found["widerThanViewport"] == []


def test_the_confirm_sheet_traps_focus_closes_on_escape_and_returns_focus(
    browser: Browser, base: str
) -> None:
    open_gallery(browser, base, 1440)
    browser.js(
        "window.trigger = [...document.querySelectorAll('#confirm .k-btn')].find(b => b.textContent.startsWith('Freeze')); window.trigger.focus(); window.trigger.click()"
    )
    browser.wait("document.querySelector('.k-sheet[role=dialog][aria-modal=true]')")
    assert browser.js("document.activeElement.textContent") == "Cancel"  # the safe choice has focus
    assert "Open positions stay open" in browser.js(
        "document.querySelector('.k-sheet').textContent"
    )
    for _ in range(5):  # Tab never leaves the sheet
        browser.key("Tab")
        assert browser.js("!!document.activeElement.closest('.k-sheet')")
    browser.key("Escape")
    browser.wait("!document.querySelector('.k-sheet')")
    assert browser.js("document.activeElement === window.trigger")


def test_a_code_is_required_before_a_sheet_that_asks_for_one_confirms(
    browser: Browser, base: str
) -> None:
    open_gallery(browser, base, 1440)
    browser.js(
        "[...document.querySelectorAll('#confirm .k-btn')].find(b => b.textContent.startsWith('Re-arm')).click()"
    )
    browser.wait("document.querySelector('.k-sheet input')")
    browser.js(
        "[...document.querySelectorAll('.k-sheet .k-btn')].find(b => b.textContent === 'Re-arm').click()"
    )
    assert (
        browser.js("document.querySelector('.k-sheet input').getAttribute('aria-invalid')")
        == "true"
    )
    assert browser.js(
        "!!document.querySelector('.k-sheet')"
    )  # still open: no code, no confirmation
    browser.key("Escape")
    browser.wait("!document.querySelector('.k-sheet')")


def test_tabs_follow_the_arrow_keys(browser: Browser, base: str) -> None:
    open_gallery(browser, base, 1440)
    browser.js("document.querySelector('#tabs [role=tab]').focus()")
    browser.key("ArrowRight")
    assert browser.js("document.activeElement.textContent") == "Trades"
    assert browser.js("document.activeElement.getAttribute('aria-selected')") == "true"
    assert (
        browser.js(
            "[...document.querySelectorAll('#tabs [role=tabpanel]')].filter(p => !p.hidden).length"
        )
        == 1
    )


def test_reduced_motion_turns_motion_off(browser: Browser, base: str) -> None:
    open_gallery(browser, base, 1440)
    browser.media(reduced_motion=True)
    assert (
        browser.js("getComputedStyle(document.documentElement).getPropertyValue('--m-base').trim()")
        == "0ms"
    )
    browser.media(reduced_motion=False)
    assert (
        browser.js("getComputedStyle(document.documentElement).getPropertyValue('--m-base').trim()")
        == "200ms"
    )


def test_the_privacy_mask_blurs_amounts_and_hides_them_from_screen_readers(
    browser: Browser, base: str
) -> None:
    open_gallery(browser, base, 1440)
    browser.js("document.querySelector('#privacy .k-privacy').click()")
    assert browser.js("document.documentElement.classList.contains('privacy-on')")
    assert browser.js("document.querySelector('.k-private').getAttribute('aria-hidden')") == "true"
    assert "blur" in browser.js("getComputedStyle(document.querySelector('.k-private')).filter")
    browser.js("document.querySelector('#privacy .k-privacy').click()")
    assert not browser.js("document.documentElement.classList.contains('privacy-on')")


def test_a_term_explains_itself_on_focus(browser: Browser, base: str) -> None:
    open_gallery(browser, base, 390)
    browser.js("document.querySelector('.k-term').focus()")
    browser.wait("getComputedStyle(document.querySelector('.k-term-tip')).visibility === 'visible'")
    assert "fallen from its highest" in browser.js(
        "document.querySelector('.k-term-tip').textContent"
    )


def test_status_is_never_colour_alone(browser: Browser, base: str) -> None:
    open_gallery(browser, base, 1440)
    words = browser.js(
        "[...document.querySelectorAll('.k-status-word')].map(w => !!w.querySelector('svg') && w.textContent.trim())"
    )
    assert words and all(words)


def test_the_guide_names_its_sources_as_links_not_raw_addresses(
    browser: Browser, base: str
) -> None:
    open_gallery(browser, base, 1440)
    source = browser.js("document.querySelector('.k-guide-source').textContent")
    assert source == "based on: journal event 4812, your Balanced profile"
    assert browser.js("document.querySelectorAll('.k-guide-source a').length") == 2


def test_the_gate_stacks_when_its_container_is_narrow(browser: Browser, base: str) -> None:
    open_gallery(browser, base, 390)
    columns = browser.js(
        "getComputedStyle(document.querySelector('.k-gate-inner')).gridTemplateColumns.split(' ').length"
    )
    assert columns == 1
