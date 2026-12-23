"""The "your AI model" page in a real browser: test a key, then save it, with no page errors."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from tests.interfaces.browser import Browser, needs_chrome, serve
from tests.interfaces.test_brain_setup import KEY, Rig
from tests.interfaces.test_dashboard import build
from tests.interfaces.test_ticket import Env, env  # noqa: F401
from tests.interfaces.test_ui_shell import sign_in

pytestmark = needs_chrome


async def test_a_key_is_tested_and_then_saved_from_the_page(env: Env, tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    site = build(
        env.plane, tmp_path, require_https=False, requests_per_minute=0, brain_setup=rig.setup
    )
    with serve(site.client.app) as url:
        b = Browser()
        try:
            sign_in(b, site, url, width=390)
            b.go(url + "/brain", ready="!document.getElementById('test').hidden")
            env.plane.clock.advance(timedelta(seconds=31))  # type: ignore[attr-defined]
            b.js(f"""
                const set = (id, v) => {{ const el = document.getElementById(id); el.value = v;
                    el.dispatchEvent(new Event(id === 'provider' ? 'change' : 'input')); }};
                set('provider', 'openai'); set('model', 'some-model'); set('key', '{KEY}');
                set('code', '{site.code()}');
                document.getElementById('test').requestSubmit();""")
            b.wait("!document.getElementById('save').hidden")
            assert rig.secrets == {} and "usage policies" in b.js(
                "document.getElementById('terms').textContent"
            )
            b.js("""document.getElementById('accepted').checked = true;
                    document.getElementById('save').requestSubmit();""")
            b.wait("document.getElementById('save-result').textContent.includes('Restart')")
            assert rig.secrets == {"openai_api_key": KEY}
            assert KEY not in b.js("document.documentElement.outerHTML")
            assert b.js("document.documentElement.scrollWidth <= window.innerWidth")
            assert not b.errors, b.errors
        finally:
            b.close()
    site.client.close()
