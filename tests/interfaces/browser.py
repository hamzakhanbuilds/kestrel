"""A real-browser harness for the dashboard (Task 8): a live uvicorn server plus headless Chrome driven over the DevTools protocol.

No Playwright and no downloads: it uses the Chrome already installed on the machine and skips the test when there is none.
"""

from __future__ import annotations

import base64
import contextlib
import itertools
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from websockets.sync.client import connect

CANDIDATES = [
    os.environ.get("CHROME_BIN", ""),
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    shutil.which("google-chrome") or "",
    shutil.which("chromium") or "",
    shutil.which("chromium-browser") or "",
]
CHROME = next((c for c in CANDIDATES if c and Path(c).exists()), None)
needs_chrome = pytest.mark.skipif(
    CHROME is None, reason="no Chrome or Chromium installed (set CHROME_BIN)"
)

# The page probe used by the UI audit: small targets, unnamed controls, contrast, overflow, headings.
PROBE = (Path(__file__).parent / "ui_probe.js").read_text(encoding="utf-8")


# axe-core, the accessibility checker. Install once with:  npm install axe-core --prefix ~/.cache/kestrel-axe-pkg  (then copy
# node_modules/axe-core/axe.min.js to ~/.cache/kestrel-axe/axe.min.js) or set AXE_JS to its path. Tests skip, saying so, when absent.
AXE_PATH = Path(
    os.environ.get("AXE_JS", str(Path.home() / ".cache" / "kestrel-axe" / "axe.min.js"))
)
needs_axe = pytest.mark.skipif(
    not AXE_PATH.exists(),
    reason=f"axe-core not found at {AXE_PATH} (see tests/interfaces/browser.py)",
)
AXE_TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa", "best-practice"]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextlib.contextmanager
def serve(app: Any, *, port: int | None = None) -> Iterator[str]:
    """Run an ASGI app on a free local port in a thread; yields its base URL."""
    import uvicorn  # noqa: PLC0415

    port = port or free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        with (
            contextlib.suppress(OSError),
            socket.create_connection(("127.0.0.1", port), timeout=0.1),
        ):
            break
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


class Browser:
    """One headless Chrome tab. Every call is synchronous; errors thrown by the page are collected in ``errors``."""

    def __init__(self) -> None:
        assert CHROME is not None
        self.port = free_port()
        self.profile = tempfile.mkdtemp(prefix="kestrel-e2e-")
        self.proc = subprocess.Popen(
            [CHROME, "--headless=new", f"--remote-debugging-port={self.port}", f"--user-data-dir={self.profile}",
             "--no-first-run", "--hide-scrollbars", "--force-color-profile=srgb", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )  # fmt: skip
        url = None
        for _ in range(150):
            with contextlib.suppress(Exception):
                tabs = json.load(
                    urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json", timeout=1)
                )  # noqa: S310
                url = next(t["webSocketDebuggerUrl"] for t in tabs if t["type"] == "page")
                break
            time.sleep(0.1)
        assert url, "Chrome did not start"
        self.ws = connect(url, max_size=2**27)
        self.ids = itertools.count(1)
        self.errors: list[str] = []
        self.network: list[dict[str, Any]] = []  # Network.* events, for the performance tests
        self.call("Page.enable")
        self.call("Runtime.enable")
        self.call("Log.enable")
        self.call(
            "Emulation.setFocusEmulationEnabled", enabled=True
        )  # focus events fire as in a focused window

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.ws.close()
        self.proc.terminate()
        with contextlib.suppress(Exception):
            self.proc.wait(timeout=5)
        shutil.rmtree(self.profile, ignore_errors=True)

    def _event(self, msg: dict[str, Any]) -> None:
        method = msg.get("method")
        if method and method.startswith("Network."):
            self.network.append(msg)
        if method == "Runtime.exceptionThrown":
            self.errors.append(
                msg["params"]["exceptionDetails"].get("exception", {}).get("description")
                or "exception"
            )
        elif method == "Runtime.consoleAPICalled" and msg["params"]["type"] == "error":
            self.errors.append(
                " ".join(
                    str(a.get("value", a.get("description", ""))) for a in msg["params"]["args"]
                )
            )
        elif method == "Log.entryAdded" and msg["params"]["entry"]["level"] == "error":
            self.errors.append(
                msg["params"]["entry"]["text"] + " " + msg["params"]["entry"].get("url", "")
            )

    def call(self, method: str, **params: Any) -> dict[str, Any]:
        mid = next(self.ids)
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        while True:
            msg = json.loads(self.ws.recv(timeout=30))
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})
            self._event(msg)

    def size(self, width: int, height: int, *, mobile: bool = False) -> None:
        self.call(
            "Emulation.setDeviceMetricsOverride",
            width=width,
            height=height,
            deviceScaleFactor=1,
            mobile=mobile,
        )

    def media(self, *, scheme: str = "light", reduced_motion: bool = False) -> None:
        self.call("Emulation.setEmulatedMedia", features=[
            {"name": "prefers-color-scheme", "value": scheme},
            {"name": "prefers-reduced-motion", "value": "reduce" if reduced_motion else "no-preference"},
        ])  # fmt: skip

    def go(self, url: str, *, ready: str = "document.readyState === 'complete'") -> None:
        self.call("Page.navigate", url=url)
        self.wait(ready)

    def js(self, expression: str) -> Any:
        r = self.call(
            "Runtime.evaluate", expression=expression, awaitPromise=True, returnByValue=True
        )
        if "exceptionDetails" in r:
            raise RuntimeError(
                r["exceptionDetails"].get("exception", {}).get("description", r["exceptionDetails"])
            )
        return r.get("result", {}).get("value")

    def wait(self, condition: str, timeout: float = 10.0) -> None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            with contextlib.suppress(RuntimeError):
                if self.js(f"!!({condition})"):
                    return
            time.sleep(0.05)
        raise AssertionError(f"timed out waiting for: {condition}")

    def key(self, key: str, *, shift: bool = False) -> None:
        codes = {"Tab": 9, "Enter": 13, "Escape": 27, "ArrowRight": 39, "ArrowLeft": 37, " ": 32}
        chars = {
            "Enter": "\r",
            " ": " ",
        }  # printable keys must carry their character or the browser performs no default action
        base = {
            "key": key,
            "code": key if key != " " else "Space",
            "windowsVirtualKeyCode": codes.get(key, 0),
            "modifiers": 8 if shift else 0,
        }
        self.call(
            "Input.dispatchKeyEvent",
            type="keyDown",
            **base,
            **({"text": chars[key]} if key in chars else {}),
        )
        self.call("Input.dispatchKeyEvent", type="keyUp", **base)

    def probe(self) -> dict[str, Any]:
        return json.loads(self.js(PROBE))

    def axe(self) -> list[dict[str, Any]]:
        """Run axe-core over the current page; returns its violations as {id, impact, help, nodes: [selectors]}."""
        self.js(AXE_PATH.read_text(encoding="utf-8"))
        raw = self.js(
            "axe.run(document, {runOnly: {type: 'tag', values: "
            + json.dumps(AXE_TAGS)
            + "}}).then(r => JSON.stringify(r.violations.map(v => "
            "({id: v.id, impact: v.impact, help: v.help, nodes: v.nodes.slice(0, 4).map(n => n.target.join(' ') + ' :: ' + (n.failureSummary || '').split('\\n')[1])}))))"
        )
        return json.loads(raw)

    def screenshot(self, path: Path) -> None:
        r = self.call("Page.captureScreenshot", format="png")
        path.write_bytes(base64.b64decode(r["data"]))
