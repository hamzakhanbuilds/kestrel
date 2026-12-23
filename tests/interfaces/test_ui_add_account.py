"""Adding another broker: the buttons that say so open the list, whichever level of detail is chosen."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.interfaces.browser import Browser, needs_chrome, serve
from tests.interfaces.test_connect import Rig
from tests.interfaces.test_ticket import Env, env  # noqa: F401
from tests.interfaces.test_ui_connect import live_site
from tests.interfaces.test_ui_shell import choose_mode, sign_in

pytestmark = needs_chrome

LIST_UP = (
    "(() => { const c = document.querySelector('#easy-connect .broker-card');"
    " if (!c) return false; const r = c.getBoundingClientRect(); return r.height > 0 && r.width > 0; })()"
)


@pytest.mark.parametrize("mode", ["easy", "standard", "pro"])
async def test_add_account_opens_the_broker_list(env: Env, tmp_path: Path, mode: str) -> None:
    site = live_site(env.plane, tmp_path / "s", Rig(tmp_path))
    with serve(site.client.app) as url:
        b = Browser()
        try:
            sign_in(b, site, url)
            if mode != "easy":
                choose_mode(b, mode)
            for way in ("switcher", "all accounts"):
                b.js("location.hash = '#/accounts'")
                b.wait("document.querySelector('.acct-card')", timeout=15)
                if way == "switcher":
                    b.js("document.getElementById('acct-chip').click()")
                    b.js(
                        "[...document.querySelectorAll('.acct-sheet button')].find(x => x.textContent.includes('Add account')).click()"
                    )
                else:
                    b.js("document.querySelector('#acct-body a[href=\"#/connect\"]').click()")
                b.wait(LIST_UP, timeout=5)
        finally:
            b.close()
    site.client.close()
