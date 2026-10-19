"""The account screens in a real browser (Task 9, Phase 6/7): the switcher in the top bar, the All accounts view, account detail,
and a two-account trade with one ineligible account - at 390 and 1440 px, by keyboard, with axe finding nothing."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.interfaces.browser import Browser, needs_chrome, serve
from tests.interfaces.test_dashboard import build
from tests.interfaces.test_ticket import OTHER, Env, env  # noqa: F401
from tests.interfaces.test_ui_shell import sign_in
from tests.risk.harness import ADAPTER

pytestmark = needs_chrome
SHOTS = Path(__file__).resolve().parents[2] / "docs/ui-audit/screens"


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    b = Browser()
    yield b
    b.close()


def open_page(browser: Browser, env: Env, tmp_path: Path, url: str, width: int) -> None:
    sign_in(browser, env.site, url, width=width)  # type: ignore[attr-defined]
    browser.wait("document.getElementById('acct-chip')", timeout=15)


@pytest.mark.parametrize("width", [390, 1440])
async def test_the_switcher_changes_only_the_view_and_is_keyboard_reachable(
    browser: Browser, env: Env, tmp_path: Path, width: int
) -> None:
    env.site = build(env.plane, tmp_path, require_https=False, requests_per_minute=0)  # type: ignore[attr-defined]
    with serve(env.site.client.app) as url:  # type: ignore[attr-defined]
        open_page(browser, env, tmp_path, url, width)
        assert browser.js(
            "document.getElementById('account-switcher-slot').classList.contains('is-ready')"
        )
        browser.js("document.getElementById('acct-chip').click()")
        browser.wait("document.querySelector('.acct-sheet')")
        rows = browser.js("[...document.querySelectorAll('.acct-row')].map(r => r.dataset.account)")
        assert rows == ["all", ADAPTER, OTHER]
        browser.js("new Promise(r => setTimeout(r, 450))")  # let the sheet finish sliding in
        found = browser.axe()
        assert not found, found[0]["nodes"] if found else found
        browser.js(f"document.querySelector('.acct-row[data-account=\"{OTHER}\"]').click()")
        browser.wait(
            f"document.getElementById('acct-chip').textContent.includes('{OTHER.title()}')"
        )
        assert (
            env.plane.system.kill_holder.holds == {}
        )  # choosing a view did nothing to any account
        # Alt+A opens it from the keyboard
        browser.call(
            "Input.dispatchKeyEvent",
            type="keyDown",
            key="a",
            code="KeyA",
            modifiers=1,
            windowsVirtualKeyCode=65,
        )
        browser.wait("document.querySelector('.acct-sheet')")
        browser.key("Escape")
        browser.wait("!document.querySelector('.acct-sheet')")
        assert not browser.errors, browser.errors


@pytest.mark.parametrize(("width", "scheme"), [(390, "light"), (1440, "dark")])
async def test_the_all_accounts_view_and_account_detail(
    browser: Browser, env: Env, tmp_path: Path, width: int, scheme: str
) -> None:
    env.site = build(env.plane, tmp_path, require_https=False, requests_per_minute=0)  # type: ignore[attr-defined]
    with serve(env.site.client.app) as url:  # type: ignore[attr-defined]
        sign_in(browser, env.site, url, width=width, scheme=scheme)  # type: ignore[attr-defined]
        browser.js("location.hash = '#/accounts'")
        browser.wait("document.querySelector('.acct-card')", timeout=15)
        assert browser.js("document.querySelectorAll('.acct-card').length") == 2
        assert browser.js("document.body.classList.contains('acct-route')")
        assert browser.js("document.documentElement.scrollWidth <= window.innerWidth + 1")
        browser.js("new Promise(r => setTimeout(r, 450))")  # let the sheet finish sliding in
        found = browser.axe()
        assert not found, found[0]["nodes"] if found else found
        SHOTS.mkdir(parents=True, exist_ok=True)
        browser.screenshot(SHOTS / f"accounts-{width}-{scheme}.png")
        browser.js(f"location.hash = '#/account/{ADAPTER}'")
        browser.wait("document.getElementById('acct-one-h')", timeout=15)
        assert "Freeze this account" in browser.js(
            "document.getElementById('acct-body').textContent"
        )
        browser.js("new Promise(r => setTimeout(r, 450))")  # let the sheet finish sliding in
        found = browser.axe()
        assert not found, found[0]["nodes"] if found else found
        browser.screenshot(SHOTS / f"account-detail-{width}-{scheme}.png")
        browser.js("location.hash = '#/home'")
        browser.wait("!document.body.classList.contains('acct-route')")
        assert not browser.errors, browser.errors


@pytest.mark.parametrize("width", [390, 1440])
async def test_a_two_account_ticket_with_one_ineligible_account(
    browser: Browser, env: Env, tmp_path: Path, width: int
) -> None:
    env.rig.manager.handles[OTHER].entries_blocked = "login expired"
    env.site = build(env.plane, tmp_path, require_https=False, requests_per_minute=0)  # type: ignore[attr-defined]
    with serve(env.site.client.app) as url:  # type: ignore[attr-defined]
        sign_in(browser, env.site, url, width=width)  # type: ignore[attr-defined]
        browser.js("location.hash = '#/trade'")
        browser.wait("document.getElementById('ticket-h')", timeout=15)
        browser.js("""(() => {
            const key = document.querySelector('input[aria-label="Instrument"]');
            key.value = 'XNAS:AAPL'; key.dispatchEvent(new Event('change'));
        })()""")
        browser.wait("document.querySelectorAll('.ticket-target').length === 2", timeout=10)
        assert (
            browser.js("document.querySelectorAll('.ticket-target input:checked').length") == 0
        )  # nothing chosen for you
        assert browser.js("document.querySelectorAll('.ticket-target input:disabled').length") == 1
        assert "login expired" in browser.js(
            "document.querySelector('.ticket-target.is-ineligible').textContent"
        )
        browser.js("""(() => {
            const set = (label, v) => { const i = document.querySelector(`input[aria-label="${label}"]`); i.value = v; i.dispatchEvent(new Event('input')); };
            set('Limit price', '189.35'); set('Stop price', '180.35');
            const box = document.querySelector('.ticket-target:not(.is-ineligible) input'); box.checked = true; box.dispatchEvent(new Event('change'));
        })()""")
        browser.wait("document.querySelector('.ticket-goes').textContent.includes('will go to')")
        browser.js(
            "[...document.querySelectorAll('button')].find(b => b.textContent.includes('Check the order')).click()"
        )
        browser.wait("document.getElementById('ticket-pv-h')", timeout=10)
        browser.js("new Promise(r => setTimeout(r, 450))")  # let the sheet finish sliding in
        found = browser.axe()
        assert not found, found[0]["nodes"] if found else found
        browser.js(
            "[...document.querySelectorAll('button')].find(b => b.textContent.startsWith('Send to 1 account')).click()"
        )
        browser.wait("document.querySelector('.k-sheet h2')")
        sheet = browser.js("document.querySelector('.k-sheet').textContent")
        assert ADAPTER.title() in sheet and "not moved to another account" in sheet
        browser.js(
            "[...document.querySelectorAll('.k-sheet button')].find(b => b.textContent.includes('Send')).click()"
        )
        browser.wait("document.getElementById('ticket-res-h')", timeout=15)
        assert "filled" in browser.js("document.getElementById('acct-body').textContent")
        browser.screenshot(SHOTS / f"ticket-result-{width}.png") if width == 1440 else None
        assert browser.js("document.documentElement.scrollWidth <= window.innerWidth + 1")
        assert not browser.errors, browser.errors


async def test_freeze_one_account_from_its_page_leaves_the_others(
    browser: Browser, env: Env, tmp_path: Path
) -> None:
    from bot.risk.switch_state import KillSwitchState

    env.site = build(env.plane, tmp_path, require_https=False, requests_per_minute=0)  # type: ignore[attr-defined]
    with serve(env.site.client.app) as url:  # type: ignore[attr-defined]
        sign_in(browser, env.site, url, width=1440)  # type: ignore[attr-defined]
        browser.js(f"location.hash = '#/account/{OTHER}'")
        browser.wait("document.getElementById('acct-one-h')", timeout=15)
        browser.js(
            "[...document.querySelectorAll('#acct-body button')].find(b => b.textContent.includes('Freeze this account')).click()"
        )
        browser.wait("document.querySelector('.k-sheet h2')")
        assert "Other accounts are not touched" in browser.js(
            "document.querySelector('.k-sheet').textContent"
        )
        browser.js(
            "[...document.querySelectorAll('.k-sheet button')].find(b => b.textContent.includes('Freeze now')).click()"
        )
        browser.wait(
            "[...document.querySelectorAll('#acct-body button')].some(b => b.textContent.includes('Re-arm this account'))",
            timeout=15,
        )
        holder = env.plane.system.kill_holder
        assert holder.account_state(OTHER) is KillSwitchState.FROZEN
        assert (
            holder.account_state(ADAPTER) is KillSwitchState.ARMED
            and holder.state is KillSwitchState.ARMED
        )
        assert not browser.errors, browser.errors
