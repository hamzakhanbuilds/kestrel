"""Small-size live validation: the plan really is minimum size, and the report compares live with paper from the journal."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from bot.core.config import load_config
from bot.core.enums import Mode, Side
from bot.core.journal import EventType, Journal, NewEvent, Phase
from bot.risk.limits import limits_from_mapping
from tests.learning.helpers import T0, trade
from tools import copy_check
from tools import live_validation as lv

PERIOD = (T0, T0 + timedelta(days=60))


def test_the_plan_is_valid_limits_and_far_below_the_defaults() -> None:
    result = lv.plan(D(5000), "USD", D(1))
    limits = limits_from_mapping({"profile": "conservative", **result.overrides})
    assert limits.risk_per_trade_pct <= D("0.1") and limits.max_open_positions == 2
    assert limits.max_per_instrument_pct <= 3
    assert limits.max_daily_loss_pct <= limits.max_weekly_loss_pct <= limits.max_drawdown_pct
    assert result.command.startswith("bot limits --profile conservative --set ")
    assert "gap through a stop" in " ".join(result.notes) and "20 closed trades" in " ".join(
        result.notes
    )


@pytest.mark.parametrize("equity, loss", [(0, 1), (-5, 1), (1000, 0), (1000, 50)])
def test_the_plan_refuses_nonsense(equity: int, loss: int) -> None:
    with pytest.raises(ValueError, match="must be positive"):
        lv.plan(D(equity), "USD", D(loss))


def test_the_worst_case_loss_stays_within_what_the_seller_accepts() -> None:
    result = lv.plan(D(10_000), "USD", D("0.5"))
    risk = D(result.overrides["risk_per_trade_pct"])
    assert risk * int(result.overrides["max_open_positions"]) <= D("0.5")


def test_slippage_is_signed_so_that_positive_is_worse_for_buys_and_sells() -> None:
    buy = trade(pnl="1", day=1, expected="100", entry="100.10")
    sell = trade(pnl="1", day=1, expected="100", entry="99.90", side=Side.SELL)
    better_buy = trade(pnl="1", day=1, expected="100", entry="99.95")
    assert (
        lv.slippage_bps(buy) == D(10)
        and lv.slippage_bps(sell) == D(10)
        and lv.slippage_bps(better_buy) == D(-5)
    )
    assert lv.slippage_bps(trade(pnl="1", day=1)) is None


def stats_trades(n: int, slip: str, strategy: str = "trend_following") -> list:  # type: ignore[type-arg]
    entry = str(D(100) + D(slip))
    return [trade(strategy, pnl="5", day=d, expected="100", entry=entry) for d in range(1, n + 1)]


def report(live: list, paper: list, safety: lv.SafetyStats | None = None, **kw: object):  # type: ignore[no-untyped-def,type-arg]
    return lv.build_report(
        live, paper, safety or lv.SafetyStats(kill_switch_events=1), period=PERIOD,
        assumed_slippage_bps=D(5), generated_at=datetime(2026, 10, 1, tzinfo=UTC), **kw,
    )  # fmt: skip


def test_a_clean_comparison_reports_nothing_to_chase() -> None:
    text, findings = report(stats_trades(25, "0.05"), stats_trades(25, "0.04"))
    assert findings == []
    assert "Nothing outside the tolerances" in text and "| trend_following | 25 |" in text
    assert "Past performance does not predict future results" in text


def test_slippage_far_above_the_backtest_assumption_is_flagged() -> None:
    _, findings = report(stats_trades(25, "0.50"), stats_trades(25, "0.04"))  # 50 bps live
    joined = " ".join(findings)
    assert "exceeds the backtest assumption" in joined and "worse than paper" in joined


def test_too_few_live_trades_is_flagged_not_hidden() -> None:
    _, findings = report(stats_trades(5, "0.05"), stats_trades(25, "0.05"))
    assert any("only 5 live trades" in f for f in findings)


def test_missing_expected_prices_and_no_trades_are_flagged() -> None:
    no_expected = [trade(pnl="1", day=d) for d in range(1, 30)]
    assert any("slippage cannot be judged" in f for f in report(no_expected, [])[1])
    assert any("no closed live trades" in f for f in report([], [])[1])


def test_safety_events_are_flagged() -> None:
    safety = lv.SafetyStats(
        submit_intents=10, submit_unknown=1, reconciliation_unclean=2, kill_switch_events=0
    )
    joined = " ".join(report(stats_trades(25, "0.05"), [], safety)[1])
    assert (
        "unknown outcome" in joined
        and "reconciliation mismatch" in joined
        and "kill-switch drill" in joined
    )


def test_the_report_makes_no_promises() -> None:
    text, _ = report(stats_trades(25, "0.05"), stats_trades(25, "0.04"))
    assert copy_check.scan_text(text, "validation-report.md") == []
    assert "will keep matching" in text  # stated only as something the report does NOT claim


def test_the_command_line_reads_both_journals_and_refuses_a_tampered_one(tmp_path: Path) -> None:
    data = tmp_path / "data"
    config = load_config(overrides={"data_dir": str(data)})
    live = Journal.open(config, Mode.LIVE)
    for t in stats_trades(3, "0.05"):
        live.record_trade(t)
    live.append(
        NewEvent(
            event_type=EventType.ORDER_SUBMIT,
            phase=Phase.INTENT,
            entity_type="order",
            entity_id="L-1",
            payload={"x": 1},
            ts=T0 + timedelta(days=2),
        )
    )
    live.append(
        NewEvent(
            event_type=EventType.KILL_SWITCH,
            entity_type="kill_switch",
            entity_id="ks",
            payload={"state": "frozen"},
            ts=T0 + timedelta(days=3),
        )
    )
    live.dispose()
    paper = Journal.open(config, Mode.PAPER)
    for t in stats_trades(4, "0.02"):
        paper.record_trade(t)
    paper.dispose()
    out = tmp_path / "report.md"
    argv = [
        "report",
        "--data-dir",
        str(data),
        "--from",
        "2025-01-01",
        "--to",
        "2025-12-31",
        "--assumed-slippage-bps",
        "5",
        "--out",
        str(out),
    ]
    assert lv.main(argv) == 0
    text = out.read_text()
    assert (
        "| trend_following | 3 |" in text
        and "Order submissions started | 1 |" in text
        and "Kill-switch events" in text
    )
    import sqlalchemy as sa  # noqa: PLC0415

    tampered = Journal.open(config, Mode.PAPER)
    with tampered.engine.begin() as conn:
        conn.execute(sa.text("DROP TRIGGER events_no_update"))
        conn.execute(sa.text("UPDATE events SET payload = '{\"x\": 9}' WHERE seq = 1"))
    tampered.dispose()
    assert lv.main([*argv[:-1], str(tmp_path / "refused.md")]) == 1
    assert not (tmp_path / "refused.md").exists()


def test_the_plan_command_prints_the_command(capsys: pytest.CaptureFixture[str]) -> None:
    assert lv.main(["plan", "--equity", "5000", "--max-loss-pct", "1"]) == 0
    assert "bot limits --profile conservative" in capsys.readouterr().out
    assert lv.main(["plan", "--equity", "-1"]) == 2


def test_the_paper_run_may_come_from_another_installation_and_other_dates(tmp_path: Path) -> None:
    live_dir, paper_dir = tmp_path / "live", tmp_path / "paper"
    live = Journal.open(load_config(overrides={"data_dir": str(live_dir)}), Mode.LIVE)
    for t in stats_trades(2, "0.05"):
        live.record_trade(t)
    live.dispose()
    paper = Journal.open(load_config(overrides={"data_dir": str(paper_dir)}), Mode.PAPER)
    for t in stats_trades(5, "0.01"):
        paper.record_trade(t)
    paper.dispose()
    out = tmp_path / "r.md"
    argv = [
        "report", "--data-dir", str(live_dir), "--from", "2025-01-01", "--to", "2025-12-31", "--paper-data-dir", str(paper_dir),
        "--paper-from", "2025-01-01", "--paper-to", "2025-12-31", "--assumed-slippage-bps", "5", "--out", str(out),
    ]  # fmt: skip
    assert lv.main(argv) == 0
    assert "| trend_following | 2 |" in out.read_text() and "| 5 |" in out.read_text()
