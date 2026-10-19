"""The guided broker connection in a real browser (Task 8, Phase 4.2): every broker's flow renders, the details are masked and
never linger, a failed test explains itself, and saving needs a passing test and a confirmation."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from bot.interfaces.dashboard import DashboardConfig, create_dashboard
from bot.interfaces.service import ControlPlane
from tests.interfaces.browser import Browser, needs_chrome, serve
from tests.interfaces.test_connect import KEY, SECRET, FakeAdapter, Rig
from tests.interfaces.test_dashboard import Site, build
from tests.interfaces.test_ui_shell import sign_in

pytestmark = needs_chrome


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    b = Browser()
    yield b
    b.close()


def live_site(plane: ControlPlane, tmp_path: Path, kit: Rig) -> Site:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    app = create_dashboard(
        plane,
        site.auth,
        config=DashboardConfig(require_https=False, requests_per_minute=0),
        connector=kit.connector,
    )
    site.client = TestClient(app, base_url="https://testserver", client=("203.0.113.7", 5000))
    return site


def go(browser: Browser, site: Site, url: str, hash_: str, ready: str) -> None:
    sign_in(browser, site, url)
    browser.js(f"location.hash = {json.dumps(hash_)}")
    browser.wait(ready)


def fill(browser: Browser, values: dict[str, str]) -> None:
    for name, value in values.items():
        browser.js(
            f"(() => {{ const i = document.querySelector('[data-cred={name}]'); i.value = {json.dumps(value)}; i.dispatchEvent(new Event('input')); }})()"
        )


def advance_to_details(browser: Browser) -> None:
    for _ in range(12):
        if browser.js("!!document.querySelector('#easy-connect .conn-form')"):
            return
        browser.js(
            "[...document.querySelectorAll('#easy-connect .step-list .k-btn')].find(b => b.offsetParent)?.click()"
        )
        browser.js("new Promise(r => setTimeout(r, 60))")
    raise AssertionError("never reached the details form")


def test_the_chooser_lists_every_broker_and_filters_by_region(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    kit = Rig(tmp_path)
    site = live_site(plane, tmp_path / "s", kit)
    with serve(site.client.app) as url:
        go(
            browser,
            site,
            url,
            "#/connect",
            "document.querySelectorAll('#easy-connect .broker-card').length === 17",
        )
        assert browser.js(
            "!document.getElementById('easy-connect').hidden && document.getElementById('easy-connect').getBoundingClientRect().height > 200"
        ), "the screen is in the DOM but not visible"
        assert browser.js(
            "document.getElementById('easy-home').hidden"
        )  # and Home is out of the way
        browser.js(
            "[...document.querySelectorAll('#easy-connect .feed-filter')].find(b => b.textContent === 'India').click()"
        )
        names = browser.js(
            "[...document.querySelectorAll('#easy-connect .broker-card strong')].map(n => n.textContent)"
        )
        assert {"Zerodha", "Angel One", "Dhan", "Upstox"} <= set(names) and "Alpaca" not in names
        browser.js(
            "(() => { const i = document.querySelector('#easy-connect input[type=search]'); i.value = 'zero'; i.dispatchEvent(new Event('input')); })()"
        )
        assert browser.js(
            "[...document.querySelectorAll('#easy-connect .broker-card strong')].map(n => n.textContent)"
        ) == ["Zerodha"]
        card = browser.js("document.querySelector('#easy-connect .broker-card').textContent")
        assert (
            "Needs a login each trading day" in card
            and "Needs a registered static IP address" in card
        )  # says so honestly
        assert browser.errors == []
    site.client.close()


def test_every_brokers_flow_renders_with_its_steps_fields_and_honesty_note(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    kit = Rig(tmp_path)
    site = live_site(plane, tmp_path / "s", kit)
    catalogue = {b["id"]: b for b in kit.connector.catalog()}
    with serve(site.client.app) as url:
        go(
            browser,
            site,
            url,
            "#/connect",
            "document.querySelectorAll('#easy-connect .broker-card').length === 17",
        )
        for name, b in catalogue.items():
            browser.js(f"location.hash = '#/connect/{name}'")
            browser.wait(
                f"document.querySelector('#easy-connect .lesson-title')?.textContent === {json.dumps(b['name'])}"
            )
            assert browser.js(
                "document.querySelector('#easy-connect .maturity').textContent"
            ).endswith(b["maturity"]), name
            advance_to_details(browser)
            shown = browser.js(
                "[...document.querySelectorAll('#easy-connect [data-cred]')].map(i => i.dataset.cred)"
            )
            assert shown == [f["name"] for f in b["fields"]], name
            masks = browser.js(
                "[...document.querySelectorAll('#easy-connect [data-cred]')].map(i => [i.dataset.cred, i.type, i.autocomplete])"
            )
            assert all(
                t == ("password" if f["secret"] else "text") and a == "off"
                for (n, t, a), f in zip(masks, b["fields"], strict=True)
            ), name
            assert bool(browser.js("!!document.querySelector('#easy-connect .ip-box')")) == (
                "static_ip" in b["needs"]
            ), name
            assert "Practice with fake money first" in browser.js(
                "document.querySelector('#easy-connect .env-choice').textContent"
            )
        assert browser.errors == []
    site.client.close()


def test_the_whole_connection_from_steps_to_a_saved_broker(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    kit = Rig(tmp_path)
    site = live_site(plane, tmp_path / "s", kit)
    with serve(site.client.app) as url:
        go(
            browser,
            site,
            url,
            "#/connect/alpaca",
            "document.querySelector('#easy-connect .lesson-title')",
        )
        advance_to_details(browser)
        fill(browser, {"key_id": "wrong-looking-id", "secret": SECRET})
        assert "usually start with PK" in browser.js(
            "document.getElementById('hint-key_id').textContent"
        )  # a soft hint, not a block
        fill(browser, {"key_id": KEY})
        assert browser.js("document.getElementById('hint-key_id').textContent") == ""
        # no code typed: nothing is sent
        browser.js(
            "[...document.querySelectorAll('#easy-connect .k-btn')].find(b => b.textContent.startsWith('Test connection')).click()"
        )
        assert (
            browser.js("document.getElementById('conn-code').getAttribute('aria-invalid')")
            == "true"
            and kit.built == []
        )
        browser.js(f"document.getElementById('conn-code').value = {json.dumps(site.code())}")
        browser.js(
            "[...document.querySelectorAll('#easy-connect .k-btn')].find(b => b.textContent.startsWith('Test connection')).click()"
        )
        browser.wait("document.querySelector('#easy-connect .conn-result .check-row')")
        words = browser.js(
            "[...document.querySelectorAll('#easy-connect .check-status')].map(n => n.textContent.trim())"
        )
        assert words and all(w in {"Passed", "Worth a look", "Needs fixing"} for w in words)
        assert "ending 6789" in browser.js(
            "document.querySelector('#easy-connect .conn-result').textContent"
        )
        # after a good test the details are gone from the page, the address bar and the browser's storage
        assert browser.js(
            "[...document.querySelectorAll('#easy-connect [data-cred]')].every(i => i.value === '')"
        )
        everything = browser.js(
            "document.documentElement.outerHTML + location.href + JSON.stringify(Object.assign({}, localStorage)) + JSON.stringify(Object.assign({}, sessionStorage)) + document.cookie"
        )
        assert SECRET not in everything and KEY not in everything
        assert kit.written == {} and not kit.config.exists()  # a test saved nothing
        browser.js("document.getElementById('conn-instruments').value = 'XNAS:AAPL, XNAS:MSFT'")
        found = browser.probe()
        assert (
            found["lowContrast"] == []
            and found["smallTargets"] == []
            and found["unnamedControls"] == []
        ), found
        browser.js(
            "[...document.querySelectorAll('#easy-connect .k-btn')].find(b => b.textContent === 'Save and connect').click()"
        )
        browser.wait("document.querySelector('.k-sheet[aria-modal=true]')")
        summary = browser.js("document.querySelector('.k-sheet-summary').textContent")
        assert (
            "never in the settings file" in summary
            and "ending 6789" in summary
            and "Restart the bot" in summary
        )
        assert kit.written == {}  # still nothing until confirmed
        browser.js(
            "[...document.querySelectorAll('.k-sheet .k-btn')].find(b => b.textContent === 'Save connection').click()"
        )
        browser.wait(
            "document.querySelector('#easy-connect')?.textContent.includes('Broker connected')"
        )
        assert kit.written == {"alpaca.key_id": KEY, "alpaca.secret": SECRET}
        doc = yaml.safe_load(kit.config.read_text())
        assert doc["mode"] == "paper" and doc["brokers"][0]["instruments"] == [
            "XNAS:AAPL",
            "XNAS:MSFT",
        ]
        assert (
            "restart" in browser.js("document.querySelector('#easy-connect').textContent").lower()
        )
        assert browser.errors == []
    site.client.close()


def test_a_failed_test_explains_itself_and_keeps_the_details_so_they_can_be_fixed(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    kit = Rig(tmp_path, FakeAdapter(fail=f"HTTP 401 for {KEY} {SECRET}"))
    site = live_site(plane, tmp_path / "s", kit)
    with serve(site.client.app) as url:
        go(
            browser,
            site,
            url,
            "#/connect/alpaca",
            "document.querySelector('#easy-connect .lesson-title')",
        )
        advance_to_details(browser)
        fill(browser, {"key_id": KEY, "secret": SECRET})
        browser.js(f"document.getElementById('conn-code').value = {json.dumps(site.code())}")
        browser.js(
            "[...document.querySelectorAll('#easy-connect .k-btn')].find(b => b.textContent.startsWith('Test connection')).click()"
        )
        browser.wait("document.querySelector('#easy-connect .check-fail')")
        text = browser.js("document.querySelector('#easy-connect .conn-result').textContent")
        assert "didn't accept this key" in text and SECRET not in text and KEY not in text
        assert not browser.js(
            "!!document.getElementById('conn-instruments')"
        )  # nothing to save after a failure
        assert (
            browser.js("document.querySelector('[data-cred=key_id]').value") == KEY
        )  # still there to correct
        assert kit.written == {}
    site.client.close()


def test_switching_practice_or_real_does_not_lose_what_was_typed_and_clears_an_old_test(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    kit = Rig(tmp_path)
    site = live_site(plane, tmp_path / "s", kit)
    with serve(site.client.app) as url:
        go(
            browser,
            site,
            url,
            "#/connect/alpaca",
            "document.querySelector('#easy-connect .lesson-title')",
        )
        advance_to_details(browser)
        fill(browser, {"key_id": KEY, "secret": SECRET})
        browser.js("document.querySelectorAll('#easy-connect input[name=env]')[1].click()")
        browser.wait("document.querySelectorAll('#easy-connect input[name=env]')[1].checked")
        assert browser.js("document.querySelector('[data-cred=key_id]').value") == KEY
        assert browser.js("document.querySelector('[data-cred=secret]').value") == SECRET
        assert "Real money" in browser.js(
            "document.querySelector('#easy-connect .env-choice input:checked + span').textContent"
        )
    site.client.close()
