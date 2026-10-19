"""The Easy Safety screen (Task 8, Phase 4.6) in a real browser: profile changes need the authenticator code and a plain
confirmation, pausing explains itself, the start-up check reads as a checklist, and the settings are saved."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from bot.interfaces.preferences import PreferencesStore
from bot.interfaces.service import ControlPlane
from tests.interfaces.browser import Browser, needs_chrome, serve
from tests.interfaces.test_dashboard import Site, build
from tests.interfaces.test_ui_shell import sign_in

pytestmark = needs_chrome


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    b = Browser()
    yield b
    b.close()


def open_safety(browser: Browser, site: Site, url: str) -> None:
    sign_in(browser, site, url)
    browser.js("location.hash = '#/safety'")
    browser.wait("document.querySelector('#easy-safety .profile-card')")


def click_text(browser: Browser, scope: str, text: str) -> None:
    browser.js(
        f"[...document.querySelectorAll({json.dumps(scope)})].find(b => b.textContent.trim().startsWith({json.dumps(text)})).click()"
    )


def test_the_profile_picker_shows_each_profile_on_the_customers_own_account(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    with serve(site.client.app) as url:
        open_safety(browser, site, url)
        cards = browser.js(
            "[...document.querySelectorAll('#easy-safety .profile-card')].map(c => c.textContent)"
        )
        assert len(cards) == 3 and "Conservative" in cards[0] and "Aggressive" in cards[2]
        assert all("On your account:" in c for c in cards)
        assert sum("Yours" in c for c in cards) == 1
        assert "not predictions" in browser.js(
            "document.querySelector('#easy-safety .profile-list').parentElement.textContent"
        )
    site.client.close()


def test_changing_the_profile_needs_the_code_and_says_what_will_happen(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    with serve(site.client.app) as url:
        open_safety(browser, site, url)
        before = plane.load_limits().profile.value if plane.load_limits else None
        other = "conservative" if before != "conservative" else "aggressive"
        click_text(browser, "#easy-safety .profile-card .k-btn", f"Use {other.capitalize()}")
        browser.wait("document.querySelector('.k-sheet input')")
        summary = browser.js("document.querySelector('.k-sheet-summary').textContent")
        assert (
            "risk about" in summary
            and "Open positions keep the stops" in summary
            and "not predictions" in summary
        )
        click_text(browser, ".k-sheet .k-btn", f"Use {other.capitalize()}")  # no code typed
        assert (
            browser.js("document.querySelector('.k-sheet input').getAttribute('aria-invalid')")
            == "true"
        )
        assert plane.load_limits().profile.value == before  # nothing changed without a code
        browser.js(
            f"(() => {{ const i = document.querySelector('.k-sheet input'); i.value = {json.dumps(site.code())}; }})()"
        )
        click_text(browser, ".k-sheet .k-btn", f"Use {other.capitalize()}")
        browser.wait(
            f"document.querySelector('.profile-card.is-current')?.textContent.includes('{other.capitalize()}')"
        )
        assert plane.load_limits().profile.value == other
    site.client.close()


def test_a_wrong_code_changes_nothing_and_says_so(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    with serve(site.client.app) as url:
        open_safety(browser, site, url)
        before = plane.load_limits().profile.value
        other = "conservative" if before != "conservative" else "aggressive"
        click_text(browser, "#easy-safety .profile-card .k-btn", f"Use {other.capitalize()}")
        browser.wait("document.querySelector('.k-sheet input')")
        browser.js("document.querySelector('.k-sheet input').value = '000000'")
        click_text(browser, ".k-sheet .k-btn", f"Use {other.capitalize()}")
        browser.wait("document.querySelector('.k-toast-attention')")
        assert "2FA code rejected" in browser.js(
            "document.querySelector('.k-toast-attention').textContent"
        )
        assert plane.load_limits().profile.value == before
    site.client.close()


def test_the_start_up_check_reads_as_a_checklist_with_a_next_step(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    with serve(site.client.app) as url:
        open_safety(browser, site, url)
        click_text(browser, "#easy-safety .k-btn", "Run the check")
        browser.wait(
            "document.querySelector('#easy-safety .check-row') || document.querySelector('#easy-safety .k-error')"
        )
        rows = browser.js(
            "[...document.querySelectorAll('#easy-safety .check-row')].map(r => r.textContent)"
        )
        if rows:  # the test plane may not have a preflight configured; when it does, every row has an icon word
            words = browser.js(
                "[...document.querySelectorAll('#easy-safety .check-status')].map(n => n.textContent.trim())"
            )
            assert all(w in {"Passed", "Worth a look", "Needs fixing"} for w in words)
        else:
            assert "How to fix it" in browser.js(
                "document.querySelector('#easy-safety .k-error').textContent"
            )
    site.client.close()


def test_settings_are_saved_and_a_kind_of_message_can_be_switched_off(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    with serve(site.client.app) as url:
        open_safety(browser, site, url)
        browser.js(
            "[...document.querySelectorAll('#easy-safety .k-toggle-row')].find(r => r.textContent.startsWith('When an order is filled')).querySelector('button').click()"
        )
        browser.js(
            "(() => { const s = document.querySelector('#easy-safety select'); s.value = 'dark'; s.dispatchEvent(new Event('change')); })()"
        )
        browser.wait("document.documentElement.dataset.theme === 'dark'")
        browser.js("new Promise(r => setTimeout(r, 400))")
        saved = PreferencesStore(tmp_path / "auth").get("owner")
        assert (
            saved.notifications["fills"] is False
            and saved.notifications["breakers"] is True
            and saved.theme == "dark"
        )
        found = browser.probe()
        assert (
            found["lowContrast"] == []
            and found["smallTargets"] == []
            and found["unnamedControls"] == []
        ), found
        assert browser.errors == []
    site.client.close()
