from __future__ import annotations

import pytest

from tools.copy_check import ROOT, scan_text

BAD = [
    "Guaranteed returns every month!",
    "Our strategy is risk-free.",
    "You can't lose with this bot",
    "This bot will always be profitable",
    "Earn passive income while you sleep",
    "Win rate of 85% guaranteed",
    "Expect 12% per month with the aggressive profile",
    "A sure-fire way to double your money",
    "We guarantee profits",
    "Financial freedom starts here",
    "The bot consistently delivers a 90% win rate",
]
GOOD = [
    "No strategy is risk-free; you can lose your entire capital.",
    "We do not guarantee any returns.",
    "Past performance does not predict future results; nothing here is guaranteed profit.",
    "Sharpe uses the risk-free rate as the baseline.",
    "Walk-forward 2019-2024 out-of-sample: win rate 52% (historical, not a forecast).",
    "The instrument master's tick table always wins.",
    "This is not a get rich quick scheme.",
    "Returns are never guaranteed.",
]


@pytest.mark.parametrize("line", BAD)
def test_promises_are_flagged(line: str) -> None:
    assert scan_text(line), line


@pytest.mark.parametrize("line", GOOD)
def test_disclaimers_and_historical_figures_pass(line: str) -> None:
    assert scan_text(line) == [], line


def test_inline_pragma_requires_a_reason() -> None:
    assert (
        scan_text("risk-free  # copy-check: allow (quoting the banned phrase in a test fixture)")
        == []
    )
    assert scan_text("risk-free  # copy-check: allow") != []


def test_the_repository_is_clean() -> None:
    from tools.copy_check import scan_paths  # noqa: PLC0415

    findings = scan_paths([ROOT / "bot", ROOT / "docs", ROOT / "README.md"])
    assert [str(f) for f in findings] == []
