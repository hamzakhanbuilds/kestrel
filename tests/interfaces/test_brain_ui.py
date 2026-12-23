"""The "choose your AI brain" screen in a real browser: offered at first sign-in, connect with a key,
switch back without one, plain words when the account has no credit, and no page errors."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from tests.interfaces.browser import Browser, needs_chrome, serve
from tests.interfaces.test_brain_setup import KEY, Rig
from tests.interfaces.test_dashboard import PASSWORD, build
from tests.interfaces.test_ticket import Env, env  # noqa: F401

pytestmark = needs_chrome

GROK_KEY = "xai-0123456789abcdefghij"


def first_sign_in(b: Browser, site: object, url: str, *, width: int) -> None:
    """Sign in and wait for the brain page. The shared helper waits for the dashboard, which this
    first sign-in leaves at once."""
    b.size(width, 900, mobile=width < 700)
    b.go(
        url + "/",
        ready="document.getElementById('login-form') && !document.getElementById('login-card').classList.contains('hidden')",
    )
    b.js(f"""
        document.getElementById('login-user').value = 'owner';
        document.getElementById('login-password').value = '{PASSWORD}';
        document.getElementById('login-code').value = '{site.code()}';
        document.getElementById('login-form').requestSubmit();""")  # type: ignore[attr-defined]
    b.wait("location.pathname === '/brain' && !!document.querySelector('[data-provider=openai]')")


def card(provider: str) -> str:
    return f"document.querySelector('[data-provider={provider}]')"


def connect(b: Browser, env: Env, site: object, provider: str, key: str) -> None:
    b.js(f"{card(provider)}.querySelector('button').click()")
    b.wait("!document.getElementById('connect').hidden")
    env.plane.clock.advance(timedelta(seconds=31))  # type: ignore[attr-defined]
    b.js(f"""
        document.getElementById('key').value = '{key}';
        document.getElementById('accepted').checked = true;
        document.getElementById('code').value = '{site.code()}';
        document.getElementById('connect').requestSubmit();""")  # type: ignore[attr-defined]


async def test_choose_a_brain_at_first_sign_in_and_switch(env: Env, tmp_path: Path) -> None:
    rig = Rig(tmp_path, live=True)
    site = build(
        env.plane, tmp_path, require_https=False, requests_per_minute=0, brain_setup=rig.setup
    )
    with serve(site.client.app) as url:
        b = Browser()
        try:
            first_sign_in(b, site, url, width=390)
            assert b.js("document.getElementById('skip').hidden") is False
            connect(b, env, site, "openai", KEY)
            b.wait("document.getElementById('said').textContent.includes('Now using OpenAI')")
            assert rig.secrets == {"openai_api_key": KEY}
            connect(b, env, site, "xai", GROK_KEY)
            b.wait("document.getElementById('said').textContent.includes('Now using Grok')")
            b.js(f"{card('openai')}.querySelector('button').click()")  # "Use": no key, no code
            b.wait("document.getElementById('said').textContent.includes('Now using OpenAI')")
            assert rig.config()["ai"]["hamza"]["brain"] == "openai" and len(rig.sent) == 2
            rig.fail, rig.kind = "no", "billing"
            connect(b, env, site, "claude", "sk-" + "ant-0123456789abcdefghij")
            b.wait("document.getElementById('result').textContent.includes('no credit')")
            assert b.js("document.getElementById('fix-link').href").endswith("/settings/billing")
            html = b.js("document.documentElement.outerHTML")
            assert KEY not in html and GROK_KEY not in html
            assert b.js("document.documentElement.scrollWidth <= window.innerWidth")
            assert not b.errors, b.errors
        finally:
            b.close()
    site.client.close()


async def test_a_new_computer_chooses_the_brain_before_any_broker(env: Env, tmp_path: Path) -> None:
    rig = Rig(tmp_path, {"mode": "paper"})
    site = build(
        env.plane, tmp_path, require_https=False, requests_per_minute=0, brain_setup=rig.setup
    )
    with serve(site.client.app) as url:
        b = Browser()
        try:
            first_sign_in(b, site, url, width=390)
            connect(b, env, site, "openai", KEY)
            b.wait("document.getElementById('said').textContent.includes('connect a practice')")
            assert b.js("document.getElementById('back').textContent") == "Connect a broker"
            assert b.js("document.getElementById('back').getAttribute('href')") == "/#/connect"
            assert rig.secrets == {"openai_api_key": KEY} and "enabled" not in rig.config()["ai"]
            b.go(url + "/", ready="!document.getElementById('logout').classList.contains('hidden')")
            b.js("new Promise(r => setTimeout(r, 500))")
            assert b.js("location.pathname") == "/"  # chosen, so not asked again before a broker
            assert not b.errors, b.errors
        finally:
            b.close()
    site.client.close()
