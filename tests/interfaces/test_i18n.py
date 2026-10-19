"""Languages (Task 8, Phase 7.1): the catalogues are consistent, drafts never carry risk wording, and the page follows the language
(right-to-left layout for Arabic, locale-aware money)."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from bot.interfaces.service import ControlPlane
from tests.interfaces.browser import Browser, needs_chrome, serve
from tests.interfaces.test_dashboard import build
from tests.interfaces.test_ui_shell import sign_in

STATIC = Path(__file__).resolve().parents[2] / "bot/interfaces/static"


def catalogue(code: str) -> dict[str, str]:
    return json.loads((STATIC / f"msg-{code}.json").read_text(encoding="utf-8"))


def keys(data: dict[str, str]) -> set[str]:
    return {k for k in data if k != "_meta"}


def test_drafts_are_marked_and_carry_no_risk_wording() -> None:
    for code in ("ar", "hi"):
        data = catalogue(code)
        assert data["_meta"]["status"] == "draft" and "native review" in data["_meta"]["note"]
        assert not [k for k in data if k.startswith("risk.")]
        assert keys(data) <= keys(catalogue("en"))
    assert any(k.startswith("risk.") for k in catalogue("en"))


def test_drafts_keep_every_placeholder_of_the_english_message() -> None:
    en = catalogue("en")
    for code in ("ar", "hi"):
        for k, v in catalogue(code).items():
            if k != "_meta":
                assert set(re.findall(r"\{(\w+)\}", v)) == set(re.findall(r"\{(\w+)\}", en[k])), (
                    code,
                    k,
                )


def test_every_key_the_code_uses_exists_in_english() -> None:
    en = keys(catalogue("en"))
    used: set[str] = set()
    for f in STATIC.glob("*.js"):
        used |= set(re.findall(r"\bt\(\s*\"([a-z_.0-9]+)\"", f.read_text(encoding="utf-8")))
    for f in STATIC.glob("*.html"):
        used |= set(
            re.findall(
                r'data-i18n(?:-attr)?="(?:[a-z-]+:)?([a-z_.0-9]+)"', f.read_text(encoding="utf-8")
            )
        )
    prefixes = {
        k for k in used if k.endswith(".")
    }  # t("tip." + id): at least one message must live under the prefix
    assert not [k for k in prefixes if not any(e.startswith(k) for e in en)]
    assert used - prefixes - en == set()


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    b = Browser()
    yield b
    b.close()


@needs_chrome
def test_arabic_is_right_to_left_marked_draft_and_does_not_overflow(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    with serve(site.client.app) as url:
        browser.size(390, 800, mobile=True)
        browser.go(url + "/")
        browser.js("localStorage.setItem('kestrel.lang','ar')")
        browser.go(url + "/")
        browser.wait("document.documentElement.lang === 'ar'")
        assert browser.js("document.documentElement.dir") == "rtl"
        assert (
            browser.js("document.querySelector('[data-i18n=\"login.submit\"]').textContent")
            == "تسجيل الدخول"
        )
        assert browser.js("document.documentElement.scrollWidth <= window.innerWidth + 1")
        sign_in(browser, site, url, width=390)
        browser.wait("document.getElementById('draft-banner')")
        assert browser.js("document.documentElement.scrollWidth <= window.innerWidth + 1")
        browser.js("localStorage.removeItem('kestrel.lang')")


@needs_chrome
def test_money_follows_the_language_locale(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    with serve(site.client.app) as url:
        browser.go(url + "/")
        out = browser.js(
            "import('/static/i18n.js').then(async m => { await m.initI18n('hi');"
            " return [m.currencyFormat(1234567.5,'INR'), m.currencyFormat(10,'USDT'), m.currencyFormat(5,'AED')]; })",
        )
        assert "12,34,567" in out[0] and out[1] == "10.00 USDT" and "AED" in out[2]


@needs_chrome
def test_arabic_home_is_translated_but_the_kill_sheet_risk_wording_stays_english(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    with serve(site.client.app) as url:
        browser.size(390, 800, mobile=True)
        browser.go(url + "/")
        browser.js("localStorage.setItem('kestrel.lang','ar')")
        sign_in(browser, site, url, width=390)
        browser.wait("document.querySelector('#easy-home .k-card')")
        home = browser.js("document.getElementById('easy-home').textContent")
        assert re.search(r"[؀-ۿ]", home)
        assert "Everything is running normally" not in home
        browser.js("document.getElementById('kill-handle').click()")
        browser.wait("document.querySelector('.kill-sheet')")
        browser.js("[...document.querySelectorAll('.kill-options button')][0].click()")
        browser.wait("document.querySelector('.k-sheet:not(.kill-sheet)')")
        sheet = browser.js("document.querySelector('.k-sheet:not(.kill-sheet)').textContent")
        assert "protective stops" in sheet and not re.search(r"[؀-ۿ]", sheet.replace("إ", ""))
        assert browser.js("document.documentElement.scrollWidth <= window.innerWidth + 1")
        browser.js("localStorage.removeItem('kestrel.lang')")
