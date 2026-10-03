from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from bot.backtest import lookahead
from bot.backtest.lookahead import check_no_lookahead
from bot.backtest.metrics import compute_metrics, drawdown_series, equity_returns, periods_per_year
from bot.backtest.portfolio import ClosedTrade
from bot.core.enums import Side, Timeframe
from bot.markets import RulePackRegistry
from bot.strategies.base import (
    ExitSignal,
    ParamDef,
    ParamSpace,
    Requirements,
    Strategy,
    StrategyAction,
    StrategyContext,
)
from tests.backtest.helpers import SmaCross, daily_bars, spy_spec

T0 = datetime(2024, 1, 2, tzinfo=UTC)


def curve(values: Sequence[str]) -> list[tuple[datetime, D]]:
    return [(T0 + timedelta(days=i), D(v)) for i, v in enumerate(values)]


def trade(pnl: str, bars: int = 5) -> ClosedTrade:
    return ClosedTrade(
        "XNAS:SPY", "s", Side.BUY, T0, T0 + timedelta(days=bars), D(1), D(100), D(100) + D(pnl),
        D(pnl), D(pnl), D(0), D(0), "stop", D(0), D(0), bars, "USD",
    )  # fmt: skip


def test_returns_and_drawdown_exact() -> None:
    c = curve(["100", "110", "99", "108.9", "120"])
    rets = equity_returns(c)
    assert rets[:3] == [D("0.1"), D("-0.1"), D("0.1")]
    assert abs(rets[3] - (D("120") / D("108.9") - 1)) < D("1e-20")
    dd = drawdown_series(c)
    assert dd[2] == D("0.1")  # 110 -> 99
    assert dd[4] == D(0)


def test_metrics_known_values() -> None:
    c = curve(["100", "110", "99", "108.9", "120"])
    m = compute_metrics(
        c, [trade("10"), trade("-5"), trade("15")], start_equity=D(100), total_costs=D(2)
    )
    assert m.total_return == D("0.2")
    assert m.max_drawdown == D("0.1")
    assert m.trades == 3
    assert abs(m.win_rate - D(2) / 3) < D("1e-20")  # type: ignore[operator]
    assert m.profit_factor == D(25) / D(5)
    assert abs(m.expectancy - D(20) / 3) < D("1e-20")  # type: ignore[operator]
    assert m.cost_drag == D("0.02")
    assert m.cagr is None  # under three months of data: annualising would be misleading
    assert m.sharpe is not None


def test_undefined_metrics_are_none_not_zero() -> None:
    m = compute_metrics(curve(["100"] * 10), [], start_equity=D(100))
    assert m.sharpe is None and m.sortino is None and m.profit_factor is None
    assert m.max_drawdown == 0 and m.win_rate is None and m.expectancy is None


def test_no_losing_trades_means_no_profit_factor() -> None:
    m = compute_metrics(curve(["100", "101"]), [trade("1"), trade("2")], start_equity=D(100))
    assert m.profit_factor is None and m.win_rate == 1


def test_periods_per_year() -> None:
    assert periods_per_year(curve([str(100 + i) for i in range(30)])) == 252
    weekly = [(T0 + timedelta(weeks=i), D(100)) for i in range(10)]
    assert D(51) < periods_per_year(weekly) < D(53)


class Peeker(Strategy):
    """Deliberately leaks: it knows the full-history series it was built with."""

    id = "peeker"
    future: list[D] = []  # noqa: RUF012

    @classmethod
    def parameters(cls) -> ParamSpace:
        return {"x": ParamDef(D(1), D(0), D(2), D(1))}

    @classmethod
    def requirements(cls) -> Requirements:
        return Requirements(frozenset(), frozenset({Timeframe.D1}))

    def on_bar(self, ctx: StrategyContext, instrument_key: str) -> Sequence[StrategyAction]:
        bars = ctx.bars(instrument_key)
        i = len(bars)
        if i >= len(self.future):
            return [ExitSignal(instrument_key, "peek:unknown", self.id)]
        # tomorrow's close is "known" today: the leak.  (An exit on a flat book is a no-op.)
        return [ExitSignal(instrument_key, f"peek:{self.future[i] > bars[-1].close}", self.id)]


def test_lookahead_check_passes_for_an_honest_strategy(registry: RulePackRegistry) -> None:
    spec = spy_spec()
    bars = daily_bars(registry, spec, n=260)
    report = check_no_lookahead(registry, [spec], [SmaCross], {spec.key: bars})
    assert report.passed, report.summary()
    assert report.decisions_compared > 200


def test_lookahead_check_catches_a_peeking_strategy(
    registry: RulePackRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A strategy that pre-loads the dataset it is given and reads ahead in it.

    Its decisions depend on data after "now", so removing that data must change them.
    """
    spec = spy_spec()
    bars = daily_bars(registry, spec, n=260)
    original = lookahead._run  # noqa: SLF001

    def run_with_oracle(  # type: ignore[no-untyped-def]
        registry, specs, factories, config, supplied
    ):
        Peeker.future = [b.close for b in supplied[spec.key]]
        return original(registry, specs, factories, config, supplied)

    monkeypatch.setattr(lookahead, "_run", run_with_oracle)
    report = check_no_lookahead(registry, [spec], [Peeker], {spec.key: bars})
    assert not report.passed
    assert report.mismatches
    assert "FAIL" in report.summary()
