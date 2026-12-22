"""First-load performance (Task 8, Phase 7.3) on a phone-like profile: a 390 px window, a CPU four times slower than this machine and
about 1.6 Mbps with 150 ms of latency. Budgets are enforced; the measured numbers are recorded in archive/UI_AUDIT.md."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from bot.interfaces.service import ControlPlane
from tests.interfaces.browser import Browser, needs_chrome, serve
from tests.interfaces.test_dashboard import build
from tests.interfaces.test_ui_shell import sign_in

pytestmark = needs_chrome

# budgets for a signed-in first visit to Easy Home (bytes are what crosses the network, compressed)
COLD_BYTES, WARM_BYTES, REQUESTS, CLS, LCP_MS = 45_000, 20_000, 30, 0.1, 4000

OBSERVE = """new Promise((resolve) => {
  let cls = 0, lcp = 0;
  new PerformanceObserver((l) => { for (const e of l.getEntries()) if (!e.hadRecentInput) cls += e.value; }).observe({ type: 'layout-shift', buffered: true });
  new PerformanceObserver((l) => { for (const e of l.getEntries()) lcp = e.startTime; }).observe({ type: 'largest-contentful-paint', buffered: true });
  setTimeout(() => {
    const nav = performance.getEntriesByType('navigation')[0];
    const fcp = performance.getEntriesByName('first-contentful-paint')[0];
    resolve({ cls, lcp, fcp: fcp ? fcp.startTime : 0, dcl: nav.domContentLoadedEventEnd, load: nav.loadEventEnd });
  }, 2500);
})"""


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    b = Browser()
    yield b
    b.close()


def bytes_and_requests(browser: Browser) -> tuple[int, int, list[str]]:
    sizes: dict[str, int] = {}
    urls: dict[str, str] = {}
    for m in browser.network:
        p = m.get("params", {})
        if m["method"] == "Network.requestWillBeSent":
            urls[p["requestId"]] = p["request"]["url"].split("/", 3)[-1]
        elif m["method"] == "Network.loadingFinished":
            sizes[p["requestId"]] = int(p.get("encodedDataLength", 0))
    return sum(sizes.values()), len(sizes), sorted(urls[r] for r in sizes if r in urls)


def measure(browser: Browser, url: str, *, warm: bool) -> dict[str, Any]:
    browser.call("Network.enable")
    if not warm:
        browser.call("Network.clearBrowserCache")
    browser.call("Emulation.setCPUThrottlingRate", rate=4)
    browser.call(
        "Network.emulateNetworkConditions",
        offline=False,
        latency=150,
        downloadThroughput=200_000,
        uploadThroughput=100_000,
    )
    browser.network.clear()
    browser.call("Page.navigate", url=url + "/")
    browser.wait(
        "document.readyState === 'complete' && !!document.querySelector('#easy-home .k-status')",
        timeout=45,
    )
    result = browser.js(OBSERVE)
    total, count, names = bytes_and_requests(browser)
    browser.call("Emulation.setCPUThrottlingRate", rate=1)
    browser.call(
        "Network.emulateNetworkConditions",
        offline=False,
        latency=0,
        downloadThroughput=-1,
        uploadThroughput=-1,
    )
    return {**result, "bytes": total, "requests": count, "files": names}


def test_first_load_stays_within_budget_on_a_throttled_phone(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    with serve(site.client.app) as url:
        sign_in(browser, site, url, width=390)
        cold = measure(browser, url, warm=False)
        warm = measure(browser, url, warm=True)
        print(
            "\nPERF cold:",
            json.dumps(
                {
                    k: (round(v, 3) if isinstance(v, float) else v)
                    for k, v in cold.items()
                    if k != "files"
                }
            ),
        )
        print(
            "PERF warm:",
            json.dumps(
                {
                    k: (round(v, 3) if isinstance(v, float) else v)
                    for k, v in warm.items()
                    if k != "files"
                }
            ),
        )
        print("PERF files:", cold["files"])
        assert cold["bytes"] <= COLD_BYTES, (
            f"{cold['bytes']} bytes on a cold first load (budget {COLD_BYTES}): {cold['files']}"
        )
        assert warm["bytes"] <= WARM_BYTES, (
            f"{warm['bytes']} bytes on a repeat visit (budget {WARM_BYTES})"
        )
        assert cold["requests"] <= REQUESTS, cold["files"]
        assert cold["cls"] <= CLS and warm["cls"] <= CLS, (
            f"layout shift {cold['cls']:.3f} / {warm['cls']:.3f}"
        )
        assert 0 < cold["lcp"] <= LCP_MS, f"largest contentful paint {cold['lcp']:.0f} ms"
        assert not any(
            f.endswith(("connect.js", "gate.js", "ask.js", "brokers.json")) for f in cold["files"]
        )  # route-only code isn't loaded up front
        assert not any(
            f.endswith(("design.js", "mascot.png")) for f in cold["files"]
        )  # nor the gallery or the sign-in picture
    site.client.close()


@pytest.mark.parametrize("width", [360, 390, 430, 768, 1440])
def test_the_top_bar_does_not_change_height_when_the_session_answers(
    browser: Browser, plane: ControlPlane, tmp_path: Path, width: int
) -> None:
    """The bar used to grow by a row once its tools arrived, pushing the whole page down (a 0.29 layout shift on a phone)."""
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    with serve(site.client.app) as url:
        sign_in(browser, site, url, width=width)
        browser.call(
            "Page.addScriptToEvaluateOnNewDocument",
            source="window.__bar = []; new MutationObserver(() => {}); document.addEventListener('DOMContentLoaded', () => { const f = () => { const b = document.getElementById('banner'); if (b) window.__bar.push(Math.round(b.getBoundingClientRect().height)); requestAnimationFrame(f); }; f(); });",
        )
        browser.call("Emulation.setCPUThrottlingRate", rate=4)
        browser.call("Network.enable")
        browser.call(
            "Network.emulateNetworkConditions",
            offline=False,
            latency=150,
            downloadThroughput=200_000,
            uploadThroughput=100_000,
        )
        browser.call("Page.navigate", url=url + "/")
        browser.wait(
            "document.readyState === 'complete' && !!document.querySelector('#easy-home .k-status') && document.querySelectorAll('#broker-pills .broker-pill').length > 0",
            timeout=45,
        )
        heights = browser.js("window.__bar")
        browser.call("Emulation.setCPUThrottlingRate", rate=1)
        browser.call(
            "Network.emulateNetworkConditions",
            offline=False,
            latency=0,
            downloadThroughput=-1,
            uploadThroughput=-1,
        )
        assert heights and max(heights) - min(heights) <= 8, (
            f"the top bar moved between {min(heights)} and {max(heights)} px at {width} px wide"
        )
    site.client.close()
