"""The Hamza desk in a real browser: the page runs without errors and the big switch works."""

from __future__ import annotations

from pathlib import Path

from tests.interfaces.browser import Browser, needs_chrome, serve
from tests.interfaces.test_dashboard import build
from tests.interfaces.test_hamza import IDEA, desk_for, live_desk
from tests.interfaces.test_ticket import GOOD_CODE, Env, env  # noqa: F401
from tests.interfaces.test_ui_shell import sign_in

pytestmark = needs_chrome


def _says(text: str) -> str:
    return f"document.getElementById('trade').textContent.includes('{text}')"


async def test_the_big_switch_turns_auto_trading_on_and_off(env: Env, tmp_path: Path) -> None:
    desk, llm = desk_for(env, IDEA)
    site = build(env.plane, tmp_path, require_https=False, requests_per_minute=0)
    with serve(site.client.app) as url:
        b = Browser()
        try:
            sign_in(b, site, url, width=390)
            b.go(url + "/hamza", ready=_says("Auto trading is OFF"))
            assert b.js("document.getElementById('mode').textContent") == "Paper mode"
            b.js("document.querySelector('.switch.on').click()")
            b.wait(_says("Auto trading is ON"))
            assert desk.is_on
            b.js("document.querySelector('.switch.off').click()")
            b.wait(_says("Auto trading is OFF"))
            assert not desk.is_on and llm.requests == []
            b.js("document.querySelector('[data-pane=p-chat]').click()")
            b.js(
                "document.getElementById('question').value = 'Turn it on'; document.getElementById('send').click()"
            )
            b.wait(
                "document.getElementById('chat').textContent.includes('gemini') || document.querySelectorAll('#chat .model').length === 1"
            )
            assert not desk.is_on and env.rig.broker_orders() == []
            assert b.js("document.documentElement.scrollWidth <= window.innerWidth")
            assert not b.errors, b.errors
        finally:
            b.close()
    site.client.close()


async def test_a_real_money_trade_is_approved_on_the_screen(env: Env, tmp_path: Path) -> None:
    desk, _ = live_desk(env, IDEA, autonomous=False)
    desk.arm(GOOD_CODE, by="owner", source="dashboard")
    await desk.think()
    site = build(env.plane, tmp_path, require_https=False, requests_per_minute=0)
    with serve(site.client.app) as url:
        b = Browser()
        try:
            sign_in(b, site, url, width=390)
            b.go(url + "/hamza", ready=_says("Waiting for your approval"))
            assert env.rig.broker_orders() == []
            for button in ("disarm", "kill"):  # both stay reachable on a phone
                edge = f"document.getElementById('{button}').getBoundingClientRect().right"
                assert b.js(f"{edge} <= document.documentElement.clientWidth")
            fresh = site.code()  # signing in replaced the test authorizer with a real one
            b.js(f"document.querySelector('.approval .code').value = '{fresh}'")
            b.js("document.querySelector('.approval .send').click()")
            b.wait("!document.querySelector('.approval')")
            assert env.rig.broker_orders() and desk.state()["waiting"] is None
            assert b.js("document.documentElement.scrollWidth <= window.innerWidth")
            assert not b.errors, b.errors
        finally:
            b.close()
    site.client.close()
