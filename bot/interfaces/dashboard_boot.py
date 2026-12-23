"""A screen is shown whole or not at all.

Each page carries this small style and script inside itself, so they arrive with it and cannot be refused separately. Until
every style and script file has loaded the page shows only "Loading", and if one fails it says "Reconnecting" and reloads by
itself, waiting a little longer each time. The content security policy names the two by their hash: nothing else inline runs.
"""

from __future__ import annotations

import base64
import hashlib

__all__ = ["BUSY_PAGE", "SCRIPT_HASH", "STYLE_HASH", "with_boot_guard"]

_STYLE = (
    ".hidden{display:none!important}"
    "html:not([data-ready]) body{visibility:hidden}"
    'html:not([data-ready])::after{content:"Loading\\2026";position:fixed;inset:0;display:flex;align-items:center;'
    "justify-content:center;background:#14161a;color:#e9e5da;font:16px -apple-system,system-ui,sans-serif;z-index:99999}"
    'html[data-retry]::after{content:"Reconnecting to your bot\\2026"}'
)

_SCRIPT = """(function () {
  var root = document.documentElement, failed = false;
  function count(n) { try { if (n === undefined) return +sessionStorage.getItem("kestrel.retries") || 0; sessionStorage.setItem("kestrel.retries", n); } catch (e) {} return 0; }
  function retry() {
    if (failed) return;
    failed = true;
    root.removeAttribute("data-ready");
    root.setAttribute("data-retry", "");
    var n = count();
    count(n + 1);
    setTimeout(function () { location.reload(); }, Math.min(2000 * (n + 1), 15000));
  }
  addEventListener("error", function (e) {
    var t = e.target;
    if (t && (t.tagName === "SCRIPT" || (t.tagName === "LINK" && t.rel === "stylesheet"))) retry();
  }, true);
  var stuck = setTimeout(retry, 20000);
  addEventListener("load", function () {
    clearTimeout(stuck);
    var sheets = document.querySelectorAll("link[rel=stylesheet]");
    for (var i = 0; i < sheets.length; i++) if (!sheets[i].sheet) return retry();
    if (failed) return;
    root.setAttribute("data-ready", "");
    count(0);
  });
})();"""


def _hash(text: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode() + "'"


STYLE_HASH = _hash(_STYLE)
SCRIPT_HASH = _hash(_SCRIPT)
_GUARD = f'<meta charset="utf-8">\n<style>{_STYLE}</style>\n<script>{_SCRIPT}</script>'.encode()


# Shown if a page someone navigates to is ever turned away: it tries again by itself instead of printing the server's answer.
BUSY_PAGE = (
    '<!doctype html><html lang="en" data-retry><head><meta charset="utf-8"><meta http-equiv="refresh" content="5">'
    f"<title>Reconnecting</title><style>{_STYLE}</style></head><body></body></html>"
)


def with_boot_guard(page: bytes) -> bytes:
    """The page with the guard placed ahead of the first file it loads."""
    return page.replace(b'<meta charset="utf-8">', _GUARD, 1)
