from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from itertools import pairwise

import pytest

from bot.backtest.engine import BacktestConfig
from bot.backtest.montecarlo import block_bootstrap, percentile, trade_bootstrap
from bot.backtest.portfolio import ClosedTrade
from bot.backtest.sensitivity import sensitivity_grid
from bot.backtest.walkforward import WalkForwardConfig, parameter_grid, walk_forward
from bot.core.enums import Side
from bot.markets import RulePackRegistry
from tests.backtest.helpers import SmaCross, daily_bars, spy_spec

T0 = datetime(2024, 1, 2, tzinfo=UTC)


def trade(pnl: str) -> ClosedTrade:
    return ClosedTrade(
        "XNAS:SPY", "s", Side.BUY, T0, T0 + timedelta(days=3), D(1), D(100), D(100) + D(pnl),
        D(pnl), D(pnl), D(0), D(0), "stop", D(0), D(0), 3, "USD",
    )  # fmt: skip


def test_percentile_interpolates() -> None:
    values = [D(1), D(2), D(3), D(4)]
    assert percentile(values, D(0)) == 1
    assert percentile(values, D(1)) == 4
    assert percentile(values, D("0.5")) == D("2.5")


def test_trade_bootstrap_is_reproducible_and_bounded() -> None:
    trades = [trade("300")] * 12 + [trade("-200")] * 8
    a = trade_bootstrap(trades, D(100_000), runs=300, seed=3)
    b = trade_bootstrap(trades, D(100_000), runs=300, seed=3)
    assert a == b
    assert a.p05_return <= a.median_return <= a.p95_return
    assert 0 <= a.probability_of_loss <= 1
    assert a.p95_max_drawdown >= a.median_max_drawdown >= 0
    assert a.too_thin  # 20 trades is not enough to trust


def test_losing_system_has_high_probability_of_loss() -> None:
    trades = [trade("-100")] * 30 + [trade("50")] * 5
    result = trade_bootstrap(trades, D(100_000), runs=300)
    assert result.probability_of_loss > D("0.9")


def test_block_bootstrap_needs_enough_data() -> None:
    short = [(T0 + timedelta(days=i), D(100 + i)) for i in range(5)]
    with pytest.raises(ValueError, match="too short"):
        block_bootstrap(short)
    longer = [(T0 + timedelta(days=i), D(100) + D(i % 7)) for i in range(120)]
    assert block_bootstrap(longer, runs=50).runs == 50


def test_parameter_grid_always_includes_defaults_and_respects_cap() -> None:
    space = SmaCross.parameters()
    grid = parameter_grid(space, max_combinations=10)
    defaults = {n: p.default for n, p in space.items()}
    assert defaults in grid
    assert len(grid) <= 11
    assert all(set(g) == set(space) for g in grid)


def test_walk_forward_windows_do_not_overlap_and_chosen_params_are_valid(
    registry: RulePackRegistry,
) -> None:
    spec = spy_spec()
    bars = daily_bars(registry, spec, n=520)
    wf = WalkForwardConfig(
        in_sample_bars=180, out_of_sample_bars=60, warmup_bars=100, max_combinations=4,
        optimise=("fast", "slow"), min_in_sample_trades=1,
    )  # fmt: skip
    result = walk_forward(
        registry, [spec], SmaCross, {spec.key: bars}, wf=wf, config=BacktestConfig()
    )
    assert len(result.windows) >= 3
    for prev, nxt in zip(result.windows, result.windows[1:], strict=False):
        assert prev.out_of_sample[1] <= nxt.out_of_sample[1]
        assert prev.out_of_sample[0] < nxt.out_of_sample[0]
    for w in result.windows:
        assert w.in_sample[1] == w.out_of_sample[0]  # OOS starts exactly where IS ends
        space = SmaCross.parameters()
        assert all(space[k].low <= v <= space[k].high for k, v in w.chosen.items())
    curve = result.stitched_curve
    assert all(a[0] < b[0] for a, b in pairwise(curve))
    assert result.stitched_metrics.start_equity == BacktestConfig().start_equity


def test_walk_forward_rejects_too_little_data(registry: RulePackRegistry) -> None:
    spec = spy_spec()
    bars = daily_bars(registry, spec, n=100)
    with pytest.raises(ValueError, match="not enough bars"):
        walk_forward(registry, [spec], SmaCross, {spec.key: bars})


def test_sensitivity_grid_shape(registry: RulePackRegistry) -> None:
    spec = spy_spec()
    bars = daily_bars(registry, spec, n=300)
    grid = sensitivity_grid(
        registry, [spec], SmaCross, {spec.key: bars}, x="fast", y="slow", max_steps=3
    )
    assert len(grid.values) == len(grid.y_values)
    assert all(len(row) == len(grid.x_values) for row in grid.values)
    assert grid.baseline == (D(10), D(40))
