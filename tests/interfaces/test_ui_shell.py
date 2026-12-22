"""The app shell in a real browser (Task 8, Phase 3): Easy, Standard and Pro; the kill switch one tap away on every screen in every
mode at phone and desktop width; a mode switch that sends nothing but the display preference."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from bot.interfaces.service import ControlPlane
from tests.interfaces.browser import Browser, needs_chrome, serve
from tests.interfaces.test_dashboard import PASSWORD, Site, build

pytestmark = needs_chrome

EASY_SCREENS = ["home", "activity", "learn", "safety"]


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    b = Browser()
    yield b
    b.close()


@pytest.fixture
def live(plane: ControlPlane, tmp_path: Path) -> Iterator[tuple[Site, str]]:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    with serve(site.client.app) as url:
        yield site, url
    site.client.close()


def sign_in(
    browser: Browser, site: Site, url: str, *, width: int = 1440, scheme: str = "light"
) -> None:
    # leave the last test's page first: it polls a server that has stopped, and those refusals are not this test's errors
    browser.go("about:blank")
    browser.errors.clear()
    browser.call("Network.clearBrowserCookies")
    browser.size(width, 900, mobile=width < 700)
    browser.media(scheme=scheme)
    browser.go(
        url + "/",
        ready="document.getElementById('login-form') && !document.getElementById('login-card').classList.contains('hidden')",
    )
    body = json.dumps({"user": "owner", "password": PASSWORD, "code": site.code()})
    browser.js(f"""(async () => {{
        document.getElementById('login-user').value = 'owner';
        document.getElementById('login-password').value = {json.dumps(PASSWORD)};
        document.getElementById('login-code').value = {json.dumps(json.loads(body)["code"])};
        document.getElementById('login-form').requestSubmit();
        return true; }})()""")
    browser.wait("!document.getElementById('shell-tools').classList.contains('hidden')")
    browser.wait(
        "document.querySelector('#easy-home .k-status, #easy-home .k-error') || document.body.dataset.uiMode !== 'easy'"
    )


def choose_mode(browser: Browser, mode: str) -> None:
    browser.js(f"document.querySelector('#ui-mode [data-mode={mode}]').click()")
    browser.wait(f"document.body.dataset.uiMode === '{mode}'")
    browser.js(
        "new Promise(r => setTimeout(r, 350))"
    )  # let colour transitions settle before anything is measured


def kill_control_is_one_tap_away(browser: Browser) -> None:
    """Exactly one visible, unobstructed kill control opens the kill-switch sheet."""
    target = browser.js("""(() => {
        for (const id of ['kill-handle', 'kill-btn']) {
            const el = document.getElementById(id);
            const r = el.getBoundingClientRect();
            if (!r.width || !r.height || getComputedStyle(el).display === 'none') continue;
            if (r.bottom <= 0 || r.top >= innerHeight) continue;
            const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
            if (hit && el.contains(hit)) return id;
        }
        return null; })()""")
    assert target, "no visible kill-switch control on this screen"
    browser.js(f"document.getElementById('{target}').click()")
    browser.wait("document.querySelector('.kill-sheet[role=dialog]')")
    labels = browser.js(
        "[...document.querySelectorAll('.kill-sheet .k-btn-label')].map(b => b.textContent)"
    )
    assert labels[:2] == ["Freeze", "Flatten"]
    browser.key("Escape")
    browser.wait("!document.querySelector('.kill-sheet')")


def test_new_users_land_in_easy_on_home(browser: Browser, live: tuple[Site, str]) -> None:
    site, url = live
    sign_in(browser, site, url)
    assert browser.js("document.body.dataset.uiMode") == "easy"
    assert browser.js("!document.getElementById('easy').classList.contains('hidden')")
    assert browser.js("document.getElementById('app').classList.contains('hidden')")
    assert browser.js("!document.getElementById('easy-home').hidden")
    assert browser.errors == []


@pytest.mark.parametrize("width", [390, 1440])
def test_the_kill_switch_is_one_tap_from_every_screen_in_every_mode(
    browser: Browser, live: tuple[Site, str], width: int
) -> None:
    site, url = live
    sign_in(browser, site, url, width=width)
    for screen in EASY_SCREENS:
        browser.js(f"location.hash = '#/{screen}'")
        browser.wait(f"!document.getElementById('easy-{screen}').hidden")
        kill_control_is_one_tap_away(browser)
    for mode in ("standard", "pro"):
        choose_mode(browser, mode)
        sections = browser.js(
            "[...document.querySelectorAll('#app > section')].filter(s => !s.hidden && s.id).map(s => s.id)"
        )
        for section in sections:
            browser.js(f"document.getElementById('{section}').scrollIntoView()")
            kill_control_is_one_tap_away(browser)
    assert browser.errors == []


def test_freezing_from_the_top_bar_freezes_after_a_plain_confirmation(
    browser: Browser, live: tuple[Site, str], plane: ControlPlane
) -> None:
    site, url = live
    sign_in(browser, site, url)
    browser.js("document.getElementById('kill-btn').click()")
    browser.wait("document.querySelector('.kill-sheet')")
    browser.js(
        "[...document.querySelectorAll('.kill-sheet .k-btn')].find(b => b.textContent.startsWith('Freeze')).click()"
    )
    browser.wait("document.querySelector('.k-sheet[aria-modal=true]:not(.kill-sheet)')")
    summary = browser.js("document.querySelector('.k-sheet-summary').textContent")
    assert (
        "Open positions stay open" in summary
    )  # it says exactly what happens before anything is sent
    assert plane.kill.state.value == "armed"  # nothing sent yet
    browser.js(
        "[...document.querySelectorAll('.k-sheet .k-btn')].find(b => b.textContent === 'Freeze now').click()"
    )
    browser.wait("document.getElementById('kill-btn').classList.contains('is-stopped')")
    assert plane.kill.state.value == "frozen"


def test_a_mode_switch_sends_only_the_display_preference_and_survives_a_reload(
    browser: Browser, live: tuple[Site, str], plane: ControlPlane
) -> None:
    site, url = live
    sign_in(browser, site, url)
    before = (plane.system.limits_source.path.read_bytes(), plane.journal.count_events())
    browser.call("Network.enable")
    sent: list[str] = []
    original = browser._event  # noqa: SLF001

    def spy(msg: dict) -> None:  # type: ignore[type-arg]
        if msg.get("method") == "Network.requestWillBeSent":
            req = msg["params"]["request"]
            if req["method"] != "GET":
                sent.append(req["method"] + " " + req["url"].split("//", 1)[1].split("/", 1)[1])
        original(msg)

    browser._event = spy  # type: ignore[method-assign]  # noqa: SLF001
    try:
        for mode in ("standard", "pro", "easy", "pro"):
            choose_mode(browser, mode)
            browser.wait("true")
        browser.js("new Promise(r => setTimeout(r, 300))")
    finally:
        browser._event = original  # type: ignore[method-assign]  # noqa: SLF001
        browser.call("Network.disable")
    assert sent and set(sent) == {"POST api/me/preferences"}, sent
    assert (plane.system.limits_source.path.read_bytes(), plane.journal.count_events()) == before
    assert browser.js("[...document.querySelectorAll('[data-tier=pro]')].every(s => !s.hidden)")
    browser.go(
        url + "/",
        ready="document.body.dataset.uiMode === 'pro' && !document.getElementById('app').classList.contains('hidden')",
    )
    choose_mode(browser, "standard")
    assert browser.js("[...document.querySelectorAll('[data-tier=pro]')].every(s => s.hidden)")


def test_every_easy_screen_has_a_way_to_the_details(
    browser: Browser, live: tuple[Site, str]
) -> None:
    site, url = live
    sign_in(browser, site, url)
    for screen in EASY_SCREENS:
        choose_mode(browser, "easy")
        browser.js(f"location.hash = '#/{screen}'")
        browser.wait(f"!document.getElementById('easy-{screen}').hidden")
        target = browser.js(
            f"document.querySelector('#easy-{screen} .see-details').getAttribute('href').slice(1)"
        )
        browser.js(f"document.querySelector('#easy-{screen} .see-details').click()")
        browser.wait("document.body.dataset.uiMode === 'standard'")
        assert browser.js(
            f"!document.getElementById('{target}').hidden && !document.getElementById('app').classList.contains('hidden')"
        )


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("width", [390, 768, 1440])
@pytest.mark.parametrize("mode", ["easy", "standard", "pro"])
def test_every_mode_is_readable_and_fits(
    browser: Browser, live: tuple[Site, str], mode: str, width: int, scheme: str
) -> None:
    site, url = live
    sign_in(browser, site, url, width=width, scheme=scheme)
    if mode != "easy":
        choose_mode(browser, mode)
    found = browser.probe()
    assert browser.errors == []
    assert found["lowContrast"] == [], found["lowContrast"]
    assert found["smallTargets"] == [], found["smallTargets"]
    assert found["unnamedControls"] == [], found["unnamedControls"]
    assert not found["pageOverflowsX"] and found["widerThanViewport"] == [], found[
        "widerThanViewport"
    ]
    assert any(h.startswith("H1") for h in found["headings"]) or mode == "easy"


def test_the_getting_started_card_follows_real_steps_and_disappears_when_done(
    browser: Browser, live: tuple[Site, str], plane: ControlPlane, tmp_path: Path
) -> None:
    from bot.interfaces.preferences import PreferencesStore

    site, url = live
    sign_in(browser, site, url)
    browser.wait("document.querySelector('#easy-home .setup-card')")
    labels = browser.js(
        "[...document.querySelectorAll('#easy-home .setup-item > span:not(.setup-dot):not(.visually-hidden)')].map(n => n.textContent)"
    )
    assert [x for x in labels if x] == [
        "Connect a broker",
        "Run the start-up check",
        "Pick a risk profile",
        "Try practice mode",
        "Finish your first lesson",
    ]
    broker_done = bool(plane.brokers())
    assert (
        browser.js(
            "document.querySelector('#easy-home .setup-list li').classList.contains('is-done')"
        )
        is broker_done
    )
    assert not browser.js(
        "document.querySelectorAll('#easy-home .setup-list li.is-done').length === 5"
    )  # nothing else is pre-ticked
    PreferencesStore(tmp_path / "auth").update(
        "owner",
        {
            "setup": {
                "tried_paper": True,
                "check_passed": True,
                "profile_chosen": True,
                "first_lesson_done": True,
                "lessons_done": ["kill-switch"],
            }
        },
    )
    sign_in(browser, site, url)  # a fresh page reads the saved progress
    if broker_done:
        browser.wait("!document.querySelector('#easy-home .setup-card')")
        assert browser.js("!!document.querySelector('#easy-home .k-status')")


def test_no_screen_ever_shows_a_stray_null_or_undefined(
    browser: Browser, live: tuple[Site, str]
) -> None:
    site, url = live
    sign_in(browser, site, url)
    for screen in [*EASY_SCREENS, "gate", "connect"]:
        browser.js(f"location.hash = '#/{screen}'")
        browser.js("new Promise(r => setTimeout(r, 400))")
        text = browser.js("document.querySelector('main').innerText")
        assert not re.search(r"(^|\s)(null|undefined|NaN)(\s|$)", text), f"{screen}: {text[:200]!r}"
    choose_mode(browser, "standard")
    assert not re.search(
        r"(^|\s)(null|undefined|NaN)(\s|$)", browser.js("document.querySelector('main').innerText")
    )
