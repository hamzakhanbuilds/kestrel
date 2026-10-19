"""Learn (Task 8, Phase 4.5): lessons and glossary are data files; the lessons the explanations link to exist; copy rules hold;
demos use the customer's own settings and are always labelled as examples."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from bot.interfaces.explain import CHECKS, EXPLAINERS
from bot.interfaces.preferences import PreferencesStore
from bot.interfaces.service import ControlPlane
from tests.interfaces.browser import Browser, needs_chrome, serve
from tests.interfaces.test_dashboard import build
from tests.interfaces.test_ui_shell import sign_in

STATIC = Path(__file__).resolve().parents[2] / "bot/interfaces/static"
LESSONS = json.loads((STATIC / "lessons.json").read_text(encoding="utf-8"))["lessons"]
TERMS = json.loads((STATIC / "glossary.json").read_text(encoding="utf-8"))["terms"]
LESSON_IDS = {entry["id"] for entry in LESSONS}
TERM_IDS = {entry["id"] for entry in TERMS}
BANNED = re.compile(
    r"guarantee|risk-free|can't lose|will profit|you should (buy|sell)|good time to|expect (a )?(profit|gain|return)|get rich|win rate",
    re.I,
)
DEMOS = {"risk-slider", "stop-picture", "size-picture", "limits-table", "profiles-table"}


def test_there_are_the_ten_required_lessons_with_unique_ids() -> None:
    assert {
        "what-the-bot-does",
        "risk-per-trade",
        "stop-losses",
        "position-size",
        "drawdown",
        "margin",
        "paper-vs-live",
        "risk-profiles",
        "kill-switch",
        "why-orders-get-rejected",
    } <= LESSON_IDS
    assert len(LESSON_IDS) == len(LESSONS) and len(TERM_IDS) == len(TERMS)


def test_every_lesson_is_short_complete_and_points_at_real_things() -> None:
    for lesson in LESSONS:
        assert (
            lesson["title"]
            and lesson["summary"]
            and 2 <= len(lesson["steps"]) <= 5
            and lesson["minutes"] <= 3
        ), lesson["id"]
        words = sum(len((st["heading"] + " " + st["body"]).split()) for st in lesson["steps"])
        assert words <= 260, f"{lesson['id']} is {words} words: too long for two minutes"
        assert lesson["demo"] in DEMOS | {None}, lesson["id"]
        assert set(lesson["terms"]) <= TERM_IDS, f"{lesson['id']} names unknown terms"


def test_every_glossary_entry_is_one_or_two_plain_sentences_that_point_at_a_lesson() -> None:
    for entry in TERMS:
        assert entry["term"] and 20 <= len(entry["definition"]) <= 220, entry["id"]
        assert entry["see"] in LESSON_IDS, f"{entry['id']} points at a lesson that doesn't exist"


def test_every_lesson_an_explanation_links_to_exists() -> None:
    used = {parts[3] for parts in CHECKS.values() if parts[3]}
    source = (STATIC.parent / "explain.py").read_text(encoding="utf-8")
    used |= (
        set(re.findall(r'lesson="([a-z-]+)"', source))
        | set(re.findall(r'"lesson": "([a-z-]+)"', source))
        | set(re.findall(r'lesson = "([a-z-]+)"', source))
    )
    assert used and used <= LESSON_IDS, f"explanations link to missing lessons: {used - LESSON_IDS}"
    assert EXPLAINERS  # the catalog exists


def test_lessons_and_glossary_make_no_promises_and_give_no_advice() -> None:
    for text in [json.dumps(LESSONS), json.dumps(TERMS)]:
        assert not BANNED.search(text), BANNED.search(text)


def test_the_lessons_say_what_the_code_does() -> None:
    from bot.risk.limits import profile_limits

    balanced = profile_limits("balanced")
    assert str(balanced.risk_per_trade_pct) == "0.5"
    text = json.dumps(LESSONS)
    assert (
        "first 10 live trading days" in text and "half the normal risk" in text
    )  # SPEC 1.2 ramp-up
    assert "Balanced is the default" in text


def test_the_files_are_served_to_signed_in_pages(plane: ControlPlane, tmp_path: Path) -> None:
    site = build(plane, tmp_path)
    try:
        for name in ("lessons.json", "glossary.json", "learn.js"):
            assert site.client.get(f"/static/{name}").status_code == 200
        assert (
            site.client.get("/static/lessons.json")
            .headers["content-type"]
            .startswith("application/json")
        )
        assert site.login().status_code == 200
        profiles = site.client.get("/api/profiles").json()
        assert (
            set(profiles) == {"conservative", "balanced", "aggressive"}
            and profiles["balanced"]["risk_per_trade_pct"] == "0.5"
        )
    finally:
        site.client.close()


# ------------------------------------------------------------------ in a real browser
@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    b = Browser()
    yield b
    b.close()


@needs_chrome
def test_a_lesson_demo_uses_the_customers_own_account_and_finishing_is_remembered(
    browser: Browser, plane: ControlPlane, tmp_path: Path
) -> None:
    site = build(plane, tmp_path, require_https=False, requests_per_minute=0)
    with serve(site.client.app) as url:
        sign_in(browser, site, url)
        browser.js("location.hash = '#/learn'")
        browser.wait("document.querySelectorAll('#easy-learn .lesson-card').length === 10")
        for lesson in LESSONS:  # every demo says it is an example, whatever the lesson
            if lesson["demo"]:
                browser.js(f"location.hash = '#/learn/{lesson['id']}'")
                browser.wait(
                    f"document.querySelector('#easy-learn .lesson-title')?.textContent === {json.dumps(lesson['title'])}"
                )
                assert "xample" in browser.js(
                    "document.querySelector('#easy-learn .demo-label').textContent"
                ), lesson["id"]
        browser.js("location.hash = '#/learn'")
        browser.js("location.hash = '#/learn/risk-per-trade'")
        browser.wait("document.querySelector('#easy-learn .demo-range')")
        label = browser.js("document.querySelector('#easy-learn .demo-label').textContent")
        assert "not a prediction" in label
        before = browser.js("document.querySelector('#easy-learn .demo-out').textContent")
        browser.js(
            "(() => { const r = document.querySelector('#easy-learn .demo-range'); r.value = '1'; r.dispatchEvent(new Event('input')); })()"
        )
        after = browser.js("document.querySelector('#easy-learn .demo-out').textContent")
        assert before != after and after.startswith("1% of your account is about")
        browser.js(
            "[...document.querySelectorAll('#easy-learn .k-btn')].find(b => b.textContent === 'Mark as done').click()"
        )
        browser.wait(
            "document.querySelector('#easy-learn')?.textContent.includes('You\\'ve finished this lesson')"
        )
        saved = PreferencesStore(tmp_path / "auth").get("owner").setup.model_dump()
        assert saved["first_lesson_done"] is True and saved["lessons_done"] == ["risk-per-trade"]
        browser.js("location.hash = '#/learn/glossary'")
        browser.wait("document.querySelector('#easy-learn .glossary-search')")
        browser.js(
            "(() => { const i = document.querySelector('#easy-learn .glossary-search'); i.value = 'margin'; i.dispatchEvent(new Event('input')); })()"
        )
        terms = browser.js(
            "[...document.querySelectorAll('#easy-learn dt')].map(n => n.textContent)"
        )
        assert "Margin" in terms and "Drawdown" not in terms
        found = browser.probe()
        assert (
            found["lowContrast"] == []
            and found["smallTargets"] == []
            and found["unnamedControls"] == []
        ), found
        assert browser.errors == []
    site.client.close()
