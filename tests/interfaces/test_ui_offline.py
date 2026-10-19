"""When the bot can't be reached (Task 8, Phase 7.4): the page says so plainly, keeps the last known numbers on screen with a
timestamp and marks them not live, and returns to normal by itself."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import pytest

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


def go_offline(browser: Browser, offline: bool) -> None:
    browser.call("Network.enable")
    browser.call(
        "Network.emulateNetworkConditions",
        offline=offline,
        latency=0,
        downloadThroughput=-1,
        uploadThroughput=-1,
    )


def test_losing_the_connection_keeps_the_last_numbers_dated_and_marked_not_live(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    with serve(site.client.app) as url:
        sign_in(browser, site, url)
        browser.wait("document.querySelector('#easy-home .easy-figures dd')")
        before = browser.js("document.querySelector('#easy-home .easy-figures dd').textContent")
        assert not browser.js("document.body.classList.contains('is-offline')")
        go_offline(browser, True)
        browser.wait("document.body.classList.contains('is-offline')", timeout=12)
        bar = browser.js("document.getElementById('offline-bar').textContent")
        assert (
            "Can't reach your bot" in bar
            and "may be out of date" in bar
            and re.search(r"\d{1,2}:\d{2}:\d{2}", bar)
        )
        assert not browser.js("document.getElementById('offline-bar').classList.contains('hidden')")
        assert (
            browser.js("document.querySelector('#easy-home .easy-figures dd').textContent")
            == before
        )  # not blanked, not changed
        assert (
            browser.js("getComputedStyle(document.querySelector('main')).opacity") != "1"
        )  # visibly not live
        assert (
            browser.js("document.getElementById('offline-bar').getAttribute('role')") == "status"
        )  # announced
        choose_mode(browser, "standard")
        assert "(not live)" in browser.js(
            "getComputedStyle(document.getElementById('updated'), '::after').content"
        )
        go_offline(browser, False)
        browser.wait("!document.body.classList.contains('is-offline')", timeout=12)
        assert "Reconnected" in browser.js("document.getElementById('offline-bar').textContent")
        browser.wait(
            "document.getElementById('offline-bar').classList.contains('hidden')", timeout=8
        )
        assert browser.js("getComputedStyle(document.querySelector('main')).opacity") == "1"
    site.client.close()


def test_an_action_while_offline_fails_with_a_plain_message_and_sends_nothing(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    with serve(site.client.app) as url:
        sign_in(browser, site, url)
        browser.wait("document.querySelector('#easy-home .k-status')")
        go_offline(browser, True)
        browser.js("document.getElementById('kill-btn').click()")
        browser.wait("document.querySelector('.kill-sheet')")
        browser.js(
            "[...document.querySelectorAll('.kill-sheet .k-btn')].find(b => b.textContent.startsWith('Freeze')).click()"
        )
        browser.wait("document.querySelector('.k-sheet[aria-modal=true]:not(.kill-sheet)')")
        browser.js(
            "[...document.querySelectorAll('.k-sheet .k-btn')].find(b => b.textContent === 'Freeze now').click()"
        )
        browser.wait("document.querySelector('.k-toast-attention')", timeout=10)
        assert "Can't reach your bot" in browser.js(
            "document.querySelector('.k-toast-attention').textContent"
        )
        assert plane.kill.state.value == "armed"  # nothing reached the bot
        go_offline(browser, False)
    site.client.close()
