"""Walk-forward re-optimisation (C.4, C.7): an overfit candidate (sharp peak, high PBO) is rejected; a real plateau is accepted."""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal as D

import pytest

from bot.backtest.engine import BacktestConfig
from bot.learning.optimizer import (
    BacktestEvaluator,
    OptimizerConfig,
    SegmentResult,
    lattice,
    optimize,
)
from bot.learning.promotion import EvalMetrics
from bot.learning.stats import sharpe
from bot.markets import RulePackRegistry
from tests.backtest.helpers import SmaCross, daily_bars, spy_spec

IS_BARS, OOS_BARS = 480, 240
INCUMBENT = {"fast": D(10), "slow": D(40), "stop_pct": D("0.05")}
NAMES = ("fast", "slow")


def metrics_of(returns: list[float], trades: int) -> EvalMetrics:
    equity, peak, worst = 1.0, 1.0, 0.0
    for r in returns:
        equity *= 1 + r
        peak = max(peak, equity)
        worst = max(worst, (peak - equity) / peak)
    years = len(returns) / 252
    cagr = equity ** (1 / years) - 1 if equity > 0 else -1.0
    mar = cagr / worst if worst > 0 else None
    expectancy = sum(returns) / len(returns) * 10_000
    return EvalMetrics(
        None if mar is None else D(str(round(mar, 4))),
        D(str(round(worst, 4))),
        D(str(round(expectancy, 4))),
        trades,
    )


@dataclass
class Surface:
    """A made-up strategy whose edge depends on the parameters.  Returns share one market path (like real neighbours do)."""

    edge: Callable[[Mapping[str, D], str], float]
    trades: int = 60
    calls: int = 0

    def __call__(self, params: Mapping[str, D], segment: str) -> SegmentResult:
        self.calls += 1
        n = IS_BARS if segment == "in_sample" else OOS_BARS
        market = random.Random(f"market:{segment}")
        own = random.Random(f"{sorted(params.items())}:{segment}")
        edge = self.edge(params, segment)
        returns = [edge + market.gauss(0, 0.01) + own.gauss(0, 0.002) for _ in range(n)]
        return SegmentResult(tuple(returns), metrics_of(returns, self.trades), sharpe(returns))


def plateau(strength: float = 0.004) -> Callable[[Mapping[str, D], str], float]:
    def edge(p: Mapping[str, D], segment: str) -> float:
        df, ds = (float(p["fast"]) - 17) / 12, (float(p["slow"]) - 70) / 45
        return strength * math.exp(-(df**2 + ds**2))

    return edge


CFG = OptimizerConfig(max_combinations=49, min_trades=30, min_oos_trades=15, optimise=NAMES)


def test_a_real_plateau_is_accepted_with_a_neighbourhood_winner() -> None:
    surface = Surface(plateau())
    out = optimize(SmaCross, surface, INCUMBENT, CFG)
    assert out.accepted, out.reasons
    assert (
        out.params is not None and 8 <= out.params["fast"] <= 27 and 40 <= out.params["slow"] <= 100
    )
    assert out.dsr is not None and out.dsr >= 0.95 and out.pbo is not None and out.pbo <= 0.5
    assert out.out_of_sample is not None and out.incumbent_out_of_sample is not None
    assert out.out_of_sample.oos_mar is not None and out.incumbent_out_of_sample.oos_mar is not None
    assert out.out_of_sample.oos_mar > out.incumbent_out_of_sample.oos_mar


def test_selection_never_looks_at_the_out_of_sample_window() -> None:
    seen: list[str] = []
    base = Surface(plateau())

    def spy(params: Mapping[str, D], segment: str) -> SegmentResult:
        seen.append(segment)
        return base(params, segment)

    optimize(SmaCross, spy, INCUMBENT, CFG)
    first_oos = seen.index("out_of_sample")
    assert set(seen[:first_oos]) == {
        "in_sample"
    }  # every in-sample run happens before any out-of-sample run
    assert (
        seen.count("out_of_sample") == 2
    )  # the winner and the incumbent, once each: nothing is tuned on it


def test_pure_noise_is_rejected_after_a_wide_search() -> None:
    out = optimize(SmaCross, Surface(lambda p, s: 0.0), INCUMBENT, CFG)
    assert not out.accepted and out.reasons
    assert any(
        "Deflated" in r or "Overfitting" in r or "plateau" in r or "peak" in r for r in out.reasons
    )


def test_a_lone_spike_is_not_chosen_and_the_candidate_is_rejected() -> None:
    spike = {"fast": D(17), "slow": D(70)}

    def edge(p: Mapping[str, D], segment: str) -> float:
        on_spike = all(abs(p[k] - v) < 3 for k, v in spike.items()) and p["fast"] == D(17)
        return 0.01 if on_spike and segment == "in_sample" else 0.0

    out = optimize(SmaCross, Surface(edge), INCUMBENT, CFG)
    assert not out.accepted
    assert out.params != {**INCUMBENT, **spike} or any("peak" in r for r in out.reasons)


def test_an_edge_that_vanishes_out_of_sample_is_rejected_with_the_numbers() -> None:
    inner = plateau()

    def edge(p: Mapping[str, D], segment: str) -> float:
        return inner(p, segment) if segment == "in_sample" else -0.002

    out = optimize(SmaCross, Surface(edge), INCUMBENT, CFG)
    assert not out.accepted and out.out_of_sample is not None
    assert any(r.startswith("out-of-sample") or "drawdown" in r for r in out.reasons)


def test_a_candidate_that_does_not_beat_the_incumbent_is_rejected() -> None:
    inner = plateau()

    def edge(p: Mapping[str, D], segment: str) -> float:
        # the incumbent (fast 10, slow 40) is already on the plateau's crest out of sample
        if segment == "out_of_sample":
            return 0.004 if (p["fast"], p["slow"]) == (D(10), D(40)) else 0.001
        return inner(p, segment)

    out = optimize(SmaCross, Surface(edge), INCUMBENT, CFG)
    assert not out.accepted and any("does not beat" in r for r in out.reasons)


def test_too_few_trades_makes_sets_ineligible() -> None:
    out = optimize(SmaCross, Surface(plateau(), trades=5), INCUMBENT, CFG)
    assert not out.accepted and out.eligible == 0 and "in-sample trades" in out.reasons[0]


def test_out_of_sample_drawdown_limit_is_enforced() -> None:
    inner = plateau()

    def edge(p: Mapping[str, D], segment: str) -> float:
        return inner(p, segment) if segment == "in_sample" else 0.0005

    tight = OptimizerConfig(
        max_combinations=49,
        min_trades=30,
        min_oos_trades=15,
        optimise=NAMES,
        max_drawdown=D("0.0001"),
    )
    out = optimize(SmaCross, Surface(edge), INCUMBENT, tight)
    assert not out.accepted and any("exceeds" in r and "limit" in r for r in out.reasons)


def test_config_requires_at_least_thirty_percent_out_of_sample() -> None:
    with pytest.raises(ValueError, match="30 %"):
        OptimizerConfig(oos_fraction=0.2)
    with pytest.raises(ValueError, match="30 %"):
        OptimizerConfig(oos_fraction=0.95)
    with pytest.raises(ValueError, match="even"):
        OptimizerConfig(pbo_slices=5)
    assert OptimizerConfig(oos_fraction=0.3).oos_fraction == 0.3


def test_lattice_is_regular_includes_the_incumbent_and_leaves_other_parameters_alone() -> None:
    points, tolerance = lattice(SmaCross.parameters(), NAMES, INCUMBENT, 49)
    assert {tuple(sorted(p)) for p in points} == {("fast", "slow", "stop_pct")}
    assert all(p["stop_pct"] == INCUMBENT["stop_pct"] for p in points)
    assert INCUMBENT in points and len(points) <= 50
    assert len({p["fast"] for p in points if p != INCUMBENT}) == 7 and tolerance["fast"] >= 3


def test_backtest_evaluator_splits_in_time_and_is_deterministic(registry: RulePackRegistry) -> None:
    spec = spy_spec()
    bars = daily_bars(registry, spec, n=560)
    evaluator = BacktestEvaluator(
        registry, [spec], SmaCross, {spec.key: bars}, config=BacktestConfig(), oos_fraction=0.35
    )
    first = evaluator(INCUMBENT, "in_sample")
    again = evaluator(INCUMBENT, "in_sample")
    oos = evaluator(INCUMBENT, "out_of_sample")
    assert first == again and len(first.returns) > 100 and len(oos.returns) >= int(560 * 0.30) - 5
    assert first.metrics.max_drawdown >= 0 and oos.metrics.max_drawdown >= 0
    with pytest.raises(ValueError, match="not enough bars"):
        BacktestEvaluator(
            registry, [spec], SmaCross, {spec.key: bars[:150]}, config=BacktestConfig()
        )
