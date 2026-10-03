from __future__ import annotations

from pathlib import Path

from bot.backtest.engine import BacktestConfig, BacktestEngine
from bot.backtest.metrics import compute_metrics
from bot.backtest.montecarlo import block_bootstrap, trade_bootstrap
from bot.backtest.report import DISCLAIMER, ReportInput, render_html, write_html, write_pdf
from bot.backtest.synthetic import SYNTHETIC_LABEL
from bot.markets import RulePackRegistry
from tests.backtest.helpers import SmaCross, daily_bars, spy_spec


def build(registry: RulePackRegistry) -> ReportInput:
    spec = spy_spec()
    bars = daily_bars(registry, spec, n=420)
    result = BacktestEngine.create(registry, [spec], [SmaCross], BacktestConfig()).run(
        {spec.key: bars}
    )
    metrics = compute_metrics(
        result.equity_curve, result.trades, start_equity=result.start_equity,
        total_costs=result.costs.total, bars_in_market=result.bars_in_market,
    )  # fmt: skip
    mc = [block_bootstrap(result.equity_curve, runs=100)]
    if result.trades:
        mc.append(trade_bootstrap(result.trades, result.start_equity, runs=100))
    return ReportInput(
        "Test report",
        "test_sma_cross",
        result.params["test_sma_cross"],
        result,
        metrics,
        monte_carlo=mc,
    )


def test_html_report_carries_label_and_disclaimer(registry: RulePackRegistry) -> None:
    page = render_html(build(registry))
    assert "<svg" in page
    assert SYNTHETIC_LABEL.split(" — ")[0] in page
    assert "does not promise or guarantee any return" in DISCLAIMER
    assert "not a forecast" in page
    assert "Monte Carlo" in page
    assert "<script" not in page  # self-contained and inert


def test_report_escapes_text(registry: RulePackRegistry) -> None:
    rep = build(registry)
    rep.title = "<img src=x onerror=alert(1)>"
    page = render_html(rep)
    assert "<img src=x" not in page
    assert "&lt;img" in page


def test_files_are_written(registry: RulePackRegistry, tmp_path: Path) -> None:
    rep = build(registry)
    html_path = write_html(rep, tmp_path / "r" / "report.html")
    pdf_path = write_pdf(rep, tmp_path / "r" / "report.pdf")
    assert html_path.read_text(encoding="utf-8").startswith("<!doctype html>")
    assert pdf_path.read_bytes().startswith(b"%PDF")
