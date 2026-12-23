"""The screens in a real browser, used hard: nothing is refused, nothing shows half loaded, and they come back by themselves."""

from __future__ import annotations

from pathlib import Path

from tests.interfaces.browser import Browser, needs_chrome, serve
from tests.interfaces.test_dashboard import Site, build
from tests.interfaces.test_hamza import IDEA, desk_for
from tests.interfaces.test_ticket import Env, env  # noqa: F401
from tests.interfaces.test_ui_shell import sign_in

pytestmark = needs_chrome

READY = "document.documentElement.hasAttribute('data-ready')"
STYLED = "[...document.querySelectorAll('link[rel=stylesheet]')].every(l => l.sheet && l.sheet.cssRules.length)"
DESK_UP = "document.getElementById('trade')?.textContent.includes('Auto trading is')"


def _site(env: Env, tmp_path: Path) -> Site:
    desk_for(env, IDEA)
    return build(env.plane, tmp_path, require_https=False)  # with the real request limit


def _open(b: Browser, url: str, shows: str = "true") -> None:
    b.go("about:blank")  # so what is checked next is the new page, never the one being left
    b.go(url, ready=f"{READY} && {STYLED} && {shows}")


def _refused(b: Browser) -> list[str]:
    """Anything turned away for being too many, and any page or file that did not arrive."""
    return [
        f"{e['params']['response']['status']} {e['params']['response']['url']}"
        for e in b.network
        if e["method"] == "Network.responseReceived"
        and e["params"]["response"]["status"] >= 400
        and (
            e["params"]["response"]["status"] == 429
            or "/api/" not in e["params"]["response"]["url"]
        )
    ]


async def test_heavy_use_is_never_refused(env: Env, tmp_path: Path) -> None:
    site = _site(env, tmp_path)
    with serve(site.client.app) as url:
        b = Browser()
        try:
            b.call("Network.enable")
            sign_in(b, site, url)
            for _ in range(6):  # far more than anyone does in a minute
                _open(b, url + "/hamza", DESK_UP)
                for screen in ("home", "activity", "learn", "safety", "connect"):
                    _open(b, f"{url}/?view=easy#/{screen}")
                _open(b, url + "/brain")
                b.call("Page.reload")
                b.wait(f"{READY} && {STYLED}")
            _open(b, url + "/hamza", DESK_UP)
            assert not _refused(b), _refused(b)[:10]
            broken = [e for e in b.errors if "501" not in e]  # this rig has no broker catalogue
            assert not broken, broken[:10]
        finally:
            b.close()
    site.client.close()


async def test_a_refused_file_shows_reconnecting_and_recovers(env: Env, tmp_path: Path) -> None:
    site = _site(env, tmp_path)
    with serve(site.client.app) as url:
        b = Browser()
        try:
            b.call("Network.enable")
            for blocked in ("*/static/tokens.css", "*/static/components.js"):
                b.call("Network.setBlockedURLs", urls=[blocked])
                b.go(url + "/", ready="document.documentElement.hasAttribute('data-retry')")
                assert b.js("getComputedStyle(document.body).visibility") == "hidden"
                assert "Reconnecting" in b.js(
                    "getComputedStyle(document.documentElement, '::after').content"
                )
                b.call("Network.setBlockedURLs", urls=[])
                b.wait(f"{READY} && {STYLED}", timeout=30)
        finally:
            b.close()
    site.client.close()


async def test_hidden_cards_stay_hidden_without_any_style_file(env: Env, tmp_path: Path) -> None:
    site = _site(env, tmp_path)
    with serve(site.client.app) as url:
        b = Browser()
        try:
            b.call("Network.enable")
            b.call("Network.setBlockedURLs", urls=["*.css", "*.js"])
            b.go(url + "/")
            for part in ("signup-form", "signup-code-form", "signup-elsewhere", "login-card"):
                shown = b.js(f"getComputedStyle(document.getElementById('{part}')).display")
                assert shown == "none", part
        finally:
            b.close()
    site.client.close()


async def test_an_open_desk_comes_back_after_a_restart(env: Env, tmp_path: Path) -> None:
    site = _site(env, tmp_path)
    b = Browser()
    try:
        with serve(site.client.app) as url:
            sign_in(b, site, url)
            b.go(url + "/hamza", ready=f"{READY} && {DESK_UP}")
            port = int(url.rsplit(":", 1)[1])
        b.wait("document.getElementById('mode').textContent === 'Not connected'", timeout=15)
        again = build(env.plane, tmp_path / "again", require_https=False)  # sign-ins are forgotten
        with serve(again.client.app, port=port):
            b.wait("document.getElementById('mode').textContent === 'Sign in first'", timeout=15)
        again.client.close()
    finally:
        b.close()
    site.client.close()
