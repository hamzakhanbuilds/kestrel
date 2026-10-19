"""/api/activity and the Easy Activity screen (Task 8, Phase 4.3)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from bot.core.journal import EventType, NewEvent
from bot.interfaces.service import ControlPlane
from tests.interfaces.browser import Browser, needs_chrome, serve
from tests.interfaces.test_dashboard import Site, build
from tests.interfaces.test_ui_shell import choose_mode, sign_in


def add(plane: ControlPlane, type_: EventType, payload: dict, **kw: object) -> None:  # type: ignore[type-arg]
    plane.journal.append(NewEvent(event_type=type_, payload=payload, **kw))  # type: ignore[arg-type]


def reject(plane: ControlPlane, name: str, reason: str) -> None:
    add(plane, EventType.RISK_DECISION, {
        "decision": {"approved": False, "kind": "entry", "reason": reason, "rejected_by": name, "fault": False, "orders": []},
        "inputs": {"request": {"side": "BUY", "instrument": {"symbol": "AAPL"}}}, "checks": [], "sizing": {},
    }, entity_type="decision")  # fmt: skip


def test_activity_turns_the_journal_into_plain_sentences_newest_first(
    plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path)
    try:
        assert site.login().status_code == 200
        reject(plane, "exposure", "AAPL exposure would be 16.14% of equity (limit 15%)")
        reject(plane, "fat_finger", "price too far from the market")
        data = site.client.get("/api/activity").json()
        summaries = [i["summary"] for i in data["items"]]
        assert summaries[0].startswith("Didn't buy AAPL") and "price looked too far" in summaries[0]
        assert any("too much of your account" in s for s in summaries)
        first = data["items"][0]
        assert first["source"]["type"] == "risk_decision" and first["why"] and first["what_to_do"]
        assert "currency" in data and data["as_of"]
    finally:
        site.client.close()


def test_routine_bookkeeping_is_hidden_unless_asked_for(
    plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path)
    try:
        assert site.login().status_code == 200
        add(
            plane,
            EventType.STATE_CHANGE,
            {"value": {"day": "2026-10-19"}, "version": 3},
            entity_type="state",
        )
        shown = site.client.get("/api/activity").json()["items"]
        everything = site.client.get("/api/activity?include_hidden=true").json()["items"]
        assert all(i["event_type"] != "state_change" for i in shown)
        assert any(i["event_type"] == "state_change" for i in everything)
    finally:
        site.client.close()


def test_activity_filters_by_category_and_pages_backwards(
    plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path)
    try:
        assert site.login().status_code == 200
        for n in range(5):
            reject(plane, "order_rate", f"too many orders {n}")
        add(plane, EventType.CONFIG_CHANGE, {"mode_switch": {"to": "paper"}})
        safety = site.client.get("/api/activity?category=safety").json()["items"]
        assert safety and all(i["category"] == "safety" for i in safety)
        page = site.client.get("/api/activity?limit=2").json()["items"]
        older = site.client.get(f"/api/activity?limit=2&before_seq={page[-1]['seq']}").json()[
            "items"
        ]
        assert older and all(o["seq"] < page[-1]["seq"] for o in older)
    finally:
        site.client.close()


def test_activity_needs_a_session(plane: ControlPlane, tmp_path: Path) -> None:
    site = build(plane, tmp_path)
    try:
        assert site.client.get("/api/activity").status_code == 401
    finally:
        site.client.close()


# ------------------------------------------------------------------ in a real browser
@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    if not needs_chrome.args[0]:
        b = Browser()
        yield b
        b.close()
    else:
        pytest.skip("no Chrome")
        yield None  # type: ignore[misc]


@needs_chrome
def test_the_activity_screen_shows_sentences_with_a_why_and_filters(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site: Site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    reject(plane, "exposure", "AAPL exposure would be 16.14% of equity (limit 15%)")
    add(plane, EventType.CONFIG_CHANGE, {"mode_switch": {"to": "paper"}})
    with serve(site.client.app) as url:
        sign_in(browser, site, url)
        browser.wait("document.querySelector('#home-feed .feed-item')")
        home = browser.js(
            "[...document.querySelectorAll('#home-feed .feed-summary')].map(n => n.textContent)"
        )
        assert home[0] == "The mode was switched to paper." and home[1].startswith(
            "Didn't buy AAPL"
        )  # newest first
        browser.js("location.hash = '#/activity'")
        browser.wait(
            "!document.getElementById('easy-activity').hidden && document.querySelector('#easy-activity .feed-item')"
        )
        assert (
            browser.js("document.querySelector('#easy-activity details').open") is False
        )  # collapsed until asked
        browser.js("document.querySelector('#easy-activity .feed-why summary').click()")
        body = browser.js("document.querySelector('#easy-activity .feed-why-body').textContent")
        assert "What you can do" in body and "Based on: journal event" in body
        browser.js(
            "[...document.querySelectorAll('.feed-filter')].find(b => b.textContent === 'Settings').click()"
        )
        browser.wait("document.querySelectorAll('#easy-activity .feed-item').length === 1")
        assert "switched to paper" in browser.js(
            "document.querySelector('#easy-activity .feed-summary').textContent"
        )
        found = browser.probe()
        assert (
            found["lowContrast"] == []
            and found["smallTargets"] == []
            and found["unnamedControls"] == []
        )
        choose_mode(browser, "standard")
    site.client.close()
