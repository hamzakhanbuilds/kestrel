"""Weekly walk-forward re-optimisation (TASK 4 C.4).

The search is built to distrust its own winner:

* **Selection uses in-sample data only.**  The last ``oos_fraction`` (at least 30 %) of the window is never looked at while choosing.
* **Plateaus, not peaks.**  Every parameter set is scored by its *neighbourhood*: the mean in-sample Sharpe of itself and the sets
  one grid step away, minus a penalty for the spread among them.  An isolated spike scores badly, and a winner whose neighbours are
  much worse is rejected as a sharp peak.
* **Enough trades.**  A set with fewer than ``min_trades`` in-sample trades is not eligible.
* **Deflated Sharpe Ratio** of the winner, given how many sets were tried, must reach ``min_dsr``.
* **Probability of Backtest Overfitting** (CSCV over all eligible sets' in-sample returns) must stay below ``max_pbo``.
* **Out-of-sample objective:** the winner is then run once on the unseen window.  It is accepted only if its out-of-sample MAR
  beats the incumbent's, its maximum drawdown is within the limit and not worse than the incumbent's, and its expectancy is
  positive (SPEC section 2: out-of-sample MAR subject to a drawdown limit and positive expectancy).
* **Measured costs.**  The caller passes a ``BacktestConfig`` calibrated by ``analytics.calibrate_costs`` so the search uses the costs
  the account really pays.

An accepted result is only a *candidate*: it goes into the promotion pipeline and nothing is deployed.
"""

from __future__ import annotations

import itertools
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from typing import Literal, Protocol

from bot.backtest.engine import BacktestConfig
from bot.backtest.metrics import compute_metrics, equity_returns
from bot.backtest.walkforward import run_backtest
from bot.core.instruments import InstrumentSpec
from bot.core.market import Bar
from bot.learning.promotion import EvalMetrics, beats
from bot.learning.stats import (
    deflated_sharpe_ratio,
    kurtosis,
    mean,
    pbo_cscv,
    sample_stdev,
    sharpe,
    skewness,
)
from bot.markets import RulePackRegistry
from bot.strategies.base import ParamSpace, Strategy

__all__ = [
    "BacktestEvaluator",
    "Evaluator",
    "OptimizationOutcome",
    "OptimizerConfig",
    "SegmentResult",
    "optimize",
]

Segment = Literal["in_sample", "out_of_sample"]
Params = Mapping[str, Decimal]


@dataclass(frozen=True)
class OptimizerConfig:
    oos_fraction: float = 0.30  # at least this share of the window is held out
    min_trades: int = 30  # in-sample, per parameter set
    min_oos_trades: int = 15
    max_drawdown: Decimal = Decimal("0.20")
    min_dsr: float = 0.95
    max_pbo: float = 0.50
    min_neighbors: int = 2  # a set with fewer evaluated neighbours cannot be called a plateau
    plateau_penalty: float = 0.5  # weight of the neighbourhood's spread in its score
    max_neighbor_drop: float = (
        0.5  # reject a winner whose neighbours average less than this share of its own Sharpe
    )
    max_combinations: int = 60
    pbo_slices: int = 8
    optimise: Sequence[str] | None = None

    def __post_init__(self) -> None:
        if self.oos_fraction < 0.30 or self.oos_fraction >= 0.9:
            raise ValueError("the out-of-sample share must be at least 30 % and below 90 %")
        if self.pbo_slices < 2 or self.pbo_slices % 2:
            raise ValueError("pbo_slices must be an even number")


@dataclass(frozen=True)
class SegmentResult:
    returns: tuple[float, ...]  # per-period (daily) returns of the equity curve
    metrics: EvalMetrics
    sharpe: float | None


class Evaluator(Protocol):
    def __call__(self, params: Params, segment: Segment) -> SegmentResult: ...


@dataclass
class OptimizationOutcome:
    accepted: bool
    params: dict[str, Decimal] | None
    reasons: list[str]
    trials: int
    eligible: int
    plateau_score: float | None = None
    in_sample_sharpe: float | None = None
    dsr: float | None = None
    pbo: float | None = None
    out_of_sample: EvalMetrics | None = None
    incumbent_out_of_sample: EvalMetrics | None = None
    neighbors_mean_sharpe: float | None = None
    notes: list[str] = field(default_factory=list)


class BacktestEvaluator:
    """Runs the real backtester on a time split: the first ``1 - oos_fraction`` of the bars, then the held-out rest."""

    def __init__(
        self,
        registry: RulePackRegistry,
        specs: Sequence[InstrumentSpec],
        strategy_cls: type[Strategy],
        bars: Mapping[str, Sequence[Bar]],
        *,
        config: BacktestConfig,
        oos_fraction: float = 0.30,
        warmup_bars: int = 130,
    ) -> None:
        reference = max(bars.values(), key=len)
        stamps = [b.exchange_ts for b in sorted(reference, key=lambda b: b.exchange_ts)]
        self._split = int(len(stamps) * (1 - oos_fraction))
        if self._split <= warmup_bars + 60 or len(stamps) - self._split < 40:
            raise ValueError("not enough bars for an in-sample and an out-of-sample window")
        self._stamps, self._warmup = stamps, warmup_bars
        self._registry, self._specs, self._cls = registry, specs, strategy_cls
        self._bars, self._config = bars, config

    def _window(self, segment: Segment) -> tuple[datetime, datetime, datetime]:
        stamps, split, warm = self._stamps, self._split, self._warmup
        if segment == "in_sample":
            return stamps[0], stamps[split], stamps[warm]
        return stamps[max(0, split - warm)], stamps[-1] + (stamps[-1] - stamps[-2]), stamps[split]

    def __call__(self, params: Params, segment: Segment) -> SegmentResult:
        lo, hi, start = self._window(segment)
        sliced = {k: [b for b in s if lo <= b.exchange_ts < hi] for k, s in self._bars.items()}
        cfg = replace(self._config, trading_start=start, close_at_end=True)
        cls = self._cls
        result = run_backtest(self._registry, self._specs, lambda: cls(params), sliced, cfg)
        curve = [(t, e) for t, e in result.equity_curve if t >= start]
        returns = tuple(float(r) for r in equity_returns(curve))
        metrics = compute_metrics(
            curve,
            result.trades,
            start_equity=result.start_equity,
            total_costs=result.costs.total,
            bars_in_market=result.bars_in_market,
        )
        return SegmentResult(
            returns,
            EvalMetrics(metrics.mar, metrics.max_drawdown, metrics.expectancy, metrics.trades),
            sharpe(returns),
        )


def _axis(space: ParamSpace, name: str, count: int) -> list[Decimal]:
    """``count`` evenly spaced values from the parameter's own grid, always including both ends."""
    values = space[name].grid()
    if len(values) <= count:
        return values
    picks = sorted({round(i * (len(values) - 1) / (count - 1)) for i in range(count)})
    return [values[i] for i in picks]


def lattice(
    space: ParamSpace, names: Sequence[str], base: Params, max_combinations: int
) -> tuple[list[dict[str, Decimal]], dict[str, Decimal]]:
    """A regular grid over ``names`` (the other parameters stay at ``base``), and the spacing on each axis.

    A regular grid is what makes "neighbour" meaningful: two sets are neighbours when they differ by at most one lattice step on
    every optimised parameter.  The base (incumbent) set is always evaluated, even if it is off the lattice.
    """
    per_axis = max(3, int(max_combinations ** (1 / max(len(names), 1))))
    axes = [_axis(space, n, per_axis) for n in names]
    tolerance = {
        n: max((b - a for a, b in itertools.pairwise(axis)), default=space[n].step)
        for n, axis in zip(names, axes, strict=True)
    }
    points = [
        dict(base, **dict(zip(names, combo, strict=True))) for combo in itertools.product(*axes)
    ]
    if dict(base) not in points:
        points.append(dict(base))
    return points, tolerance


def _neighbors(
    point: Params, grid: Sequence[Params], tolerance: Mapping[str, Decimal]
) -> list[int]:
    """Indices of grid points within one lattice step of ``point`` on every optimised parameter (excluding itself)."""
    return [
        i
        for i, other in enumerate(grid)
        if other != point and all(abs(other[n] - point[n]) <= tol for n, tol in tolerance.items())
    ]


def optimize(
    strategy_cls: type[Strategy],
    evaluate: Evaluator,
    incumbent: Params,
    config: OptimizerConfig | None = None,
) -> OptimizationOutcome:
    cfg = config or OptimizerConfig()
    space = strategy_cls.parameters()
    names = list(cfg.optimise) if cfg.optimise is not None else list(space)
    grid, tolerance = lattice(space, names, incumbent, cfg.max_combinations)
    runs = [evaluate(p, "in_sample") for p in grid]
    eligible = [
        i for i, r in enumerate(runs) if r.sharpe is not None and r.metrics.trades >= cfg.min_trades
    ]
    out = OptimizationOutcome(False, None, [], len(grid), len(eligible))
    if len(eligible) < 3:
        out.reasons.append(
            f"only {len(eligible)} of {len(grid)} parameter sets have {cfg.min_trades}+ in-sample trades and a defined Sharpe"
        )
        return out

    # ---- plateau scoring (in-sample only)
    scores: dict[int, tuple[float, float, int]] = {}
    for i in eligible:
        near = [j for j in _neighbors(grid[i], grid, tolerance) if j in eligible]
        if len(near) < cfg.min_neighbors:
            continue
        values = [runs[j].sharpe or 0.0 for j in (i, *near)]
        spread = sample_stdev(values) or 0.0
        scores[i] = (
            mean(values) - cfg.plateau_penalty * spread,
            mean([runs[j].sharpe or 0.0 for j in near]),
            len(near),
        )
    if not scores:
        out.reasons.append(
            "no parameter set has enough evaluated neighbours to be called a plateau"
        )
        return out
    best = max(scores, key=lambda i: (scores[i][0], -i))
    best_run = runs[best]
    chosen = grid[best]
    plateau, near_mean, _ = scores[best]
    out.plateau_score, out.in_sample_sharpe, out.neighbors_mean_sharpe = (
        plateau,
        best_run.sharpe,
        near_mean,
    )
    out.params = chosen

    # ---- sharp-peak test
    own = best_run.sharpe or 0.0
    if own > 0 and near_mean < cfg.max_neighbor_drop * own:
        out.reasons.append(
            f"sharp peak: its neighbours average a Sharpe of {near_mean:.3f} against its own {own:.3f}"
        )
    if own <= 0:
        out.reasons.append("the best neighbourhood has no positive in-sample Sharpe")

    # ---- Deflated Sharpe Ratio of the winner, given every set that was tried
    trial_sharpes = [r.sharpe for r in runs if r.sharpe is not None]
    variance = (sample_stdev(trial_sharpes) or 0.0) ** 2
    returns = list(best_run.returns)
    out.dsr = deflated_sharpe_ratio(
        own,
        n_obs=len(returns),
        skew=skewness(returns),
        kurt=kurtosis(returns),
        n_trials=len(grid),
        trial_sharpe_variance=variance,
    )
    if out.dsr < cfg.min_dsr:
        out.reasons.append(
            f"Deflated Sharpe Ratio {out.dsr:.2f} is below {cfg.min_dsr:.2f} after {len(grid)} trials"
        )

    # ---- Probability of Backtest Overfitting over all eligible sets
    length = min(len(runs[i].returns) for i in eligible)
    matrix = [list(runs[i].returns[-length:]) for i in eligible]
    try:
        out.pbo = pbo_cscv(matrix, cfg.pbo_slices).pbo
    except ValueError as exc:
        out.reasons.append(f"PBO could not be computed ({exc})")
    else:
        if out.pbo > cfg.max_pbo:
            out.reasons.append(
                f"Probability of Backtest Overfitting {out.pbo:.2f} is above {cfg.max_pbo:.2f}"
            )

    # ---- the held-out window, once, for the winner and the incumbent
    if out.reasons:
        return out  # rejected before the unseen window was spent on it
    candidate_oos = evaluate(chosen, "out_of_sample").metrics
    incumbent_oos = evaluate(incumbent, "out_of_sample").metrics
    out.out_of_sample, out.incumbent_out_of_sample = candidate_oos, incumbent_oos
    if candidate_oos.max_drawdown > cfg.max_drawdown:
        out.reasons.append(
            f"out-of-sample drawdown {candidate_oos.max_drawdown:.1%} exceeds the {cfg.max_drawdown:.0%} limit"
        )
    ok, why = beats(candidate_oos, incumbent_oos, min_trades=cfg.min_oos_trades)
    if not ok:
        out.reasons.extend(f"out-of-sample: {r}" for r in why)
    if dict(chosen) == dict(incumbent):
        out.reasons.append("the best plateau is the incumbent's own parameters: nothing to change")
    out.accepted = not out.reasons
    return out
