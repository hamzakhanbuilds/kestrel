"""Walk-forward optimisation (SPEC §10): fit on a window, test on the data that follows it.

For each window the parameters are chosen using **only** the in-sample bars; the chosen parameters
are then run on the unseen out-of-sample bars.  Stitching the out-of-sample segments gives the only
performance figure this module treats as meaningful.  In-sample numbers are reported beside it so
the degradation (the usual symptom of over-fitting) is visible rather than hidden.

Over-fit flags are conservative: the strategy is flagged when out-of-sample risk-adjusted return
falls below half of in-sample, when the out-of-sample result is negative, or when the chosen
parameters jump around between windows (the optimum is noise, not structure).
"""

from __future__ import annotations

import itertools
import random
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal

from bot.backtest.engine import BacktestConfig, BacktestEngine, BacktestResult
from bot.backtest.metrics import PerformanceMetrics, compute_metrics, periods_per_year
from bot.backtest.portfolio import ClosedTrade
from bot.core.decimals import ZERO
from bot.core.instruments import InstrumentSpec
from bot.core.market import Bar
from bot.markets import RulePackRegistry
from bot.strategies.base import ParamSpace, Strategy

__all__ = [
    "Objective",
    "WalkForwardConfig",
    "WalkForwardResult",
    "WindowResult",
    "parameter_grid",
    "run_backtest",
    "walk_forward",
]

Objective = Callable[[PerformanceMetrics], Decimal | None]
StrategyFactoryFor = Callable[[Mapping[str, Decimal]], Callable[[], Strategy]]


def sharpe_objective(m: PerformanceMetrics) -> Decimal | None:
    return m.sharpe


def parameter_grid(
    space: ParamSpace,
    *,
    names: Sequence[str] | None = None,
    max_combinations: int = 40,
    seed: int = 1,
) -> list[dict[str, Decimal]]:
    """Grid over ``names`` (default all), others at default; randomly thinned past the cap.

    The default parameter set is always included so the optimiser can only ever do *at least as
    well in-sample* as the shipped defaults.
    """
    chosen = list(names) if names is not None else list(space)
    defaults = {n: p.default for n, p in space.items()}
    axes = [space[n].grid() for n in chosen]
    combos = [
        dict(defaults, **dict(zip(chosen, values, strict=True)))
        for values in itertools.product(*axes)
    ]
    if len(combos) > max_combinations:
        rng = random.Random(seed)
        combos = rng.sample(combos, max_combinations)
    if defaults not in combos:
        combos.append(defaults)
    return combos


def run_backtest(
    registry: RulePackRegistry,
    specs: Sequence[InstrumentSpec],
    factory: Callable[[], Strategy] | Sequence[Callable[[], Strategy]],
    bars: Mapping[str, Sequence[Bar]],
    config: BacktestConfig | None = None,
) -> BacktestResult:
    factories = [factory] if callable(factory) else list(factory)
    return BacktestEngine.create(registry, specs, factories, config).run(bars)


@dataclass(frozen=True)
class WalkForwardConfig:
    in_sample_bars: int = 252
    out_of_sample_bars: int = 63
    warmup_bars: int = 130  # extra history before each window so indicators are warm
    anchored: bool = False  # True: the in-sample window grows from the start
    min_in_sample_trades: int = 5  # parameter sets with fewer trades are not eligible
    max_combinations: int = 40
    optimise: Sequence[str] | None = None
    objective: Objective = sharpe_objective


@dataclass(frozen=True)
class WindowResult:
    index: int
    in_sample: tuple[datetime, datetime]
    out_of_sample: tuple[datetime, datetime]
    chosen: dict[str, Decimal]
    in_sample_metrics: PerformanceMetrics
    out_of_sample_metrics: PerformanceMetrics
    combos_tested: int
    eligible_combos: int


@dataclass
class WalkForwardResult:
    windows: list[WindowResult]
    stitched_curve: list[tuple[datetime, Decimal]]
    stitched_trades: list[ClosedTrade]
    stitched_metrics: PerformanceMetrics
    mean_in_sample_sharpe: Decimal | None
    mean_out_of_sample_sharpe: Decimal | None
    flags: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def overfit(self) -> bool:
        return bool(self.flags)

    @property
    def efficiency(self) -> Decimal | None:
        """Out-of-sample / in-sample mean Sharpe; near 1 is healthy, near 0 or negative is not."""
        i, o = self.mean_in_sample_sharpe, self.mean_out_of_sample_sharpe
        return o / i if i is not None and o is not None and i > 0 else None


def _slice(bars: Mapping[str, Sequence[Bar]], lo: datetime, hi: datetime) -> dict[str, list[Bar]]:
    return {k: [b for b in s if lo <= b.exchange_ts < hi] for k, s in bars.items()}


def _metrics(result: BacktestResult) -> PerformanceMetrics:
    return compute_metrics(
        result.equity_curve,
        result.trades,
        start_equity=result.start_equity,
        total_costs=result.costs.total,
        bars_in_market=result.bars_in_market,
    )


def _mean(values: Sequence[Decimal]) -> Decimal | None:
    return sum(values, ZERO) / len(values) if values else None


@dataclass(frozen=True)
class _Env:
    registry: RulePackRegistry
    specs: Sequence[InstrumentSpec]
    strategy_cls: type[Strategy]
    bars: Mapping[str, Sequence[Bar]]
    wf: WalkForwardConfig
    cfg: BacktestConfig
    grid: Sequence[dict[str, Decimal]]

    def factory(self, params: Mapping[str, Decimal]) -> Callable[[], Strategy]:
        cls = self.strategy_cls
        return lambda: cls(params)

    def run(
        self, params: Mapping[str, Decimal], lo: datetime, hi: datetime, trading_start: datetime
    ) -> BacktestResult:
        cfg = replace(self.cfg, trading_start=trading_start, close_at_end=True)
        sliced = _slice(self.bars, lo, hi)
        return run_backtest(self.registry, self.specs, self.factory(params), sliced, cfg)


def _fit(
    env: _Env, lo: datetime, hi: datetime, trading_start: datetime
) -> tuple[dict[str, Decimal], PerformanceMetrics, int]:
    """Pick parameters using only bars in ``[lo, hi)``.  Returns (params, metrics, eligible)."""
    scored: list[tuple[Decimal, dict[str, Decimal], PerformanceMetrics]] = []
    for params in env.grid:
        metrics = _metrics(env.run(params, lo, hi, trading_start))
        score = env.wf.objective(metrics)
        if score is not None and metrics.trades >= env.wf.min_in_sample_trades:
            scored.append((score, dict(params), metrics))
    if scored:
        _, chosen, metrics = max(scored, key=lambda t: t[0])
        return chosen, metrics, len(scored)
    # Nothing eligible: trade the defaults and say so, rather than silently skipping the window.
    defaults = {n: p.default for n, p in env.strategy_cls.parameters().items()}
    return defaults, _metrics(env.run(defaults, lo, hi, trading_start)), 0


def walk_forward(
    registry: RulePackRegistry,
    specs: Sequence[InstrumentSpec],
    strategy_cls: type[Strategy],
    bars: Mapping[str, Sequence[Bar]],
    *,
    wf: WalkForwardConfig | None = None,
    config: BacktestConfig | None = None,
) -> WalkForwardResult:
    wf = wf or WalkForwardConfig()
    cfg = config or BacktestConfig()
    reference = max(bars.values(), key=len)
    stamps = [b.exchange_ts for b in sorted(reference, key=lambda b: b.exchange_ts)]
    if len(stamps) < wf.in_sample_bars + wf.out_of_sample_bars:
        raise ValueError("not enough bars for one walk-forward window")
    grid = parameter_grid(
        strategy_cls.parameters(), names=wf.optimise, max_combinations=wf.max_combinations
    )
    env = _Env(registry, specs, strategy_cls, bars, wf, cfg, grid)
    step = stamps[-1] - stamps[-2]
    windows: list[WindowResult] = []
    segments: list[BacktestResult] = []
    start = 0
    while (oos_hi := start + wf.in_sample_bars + wf.out_of_sample_bars) <= len(stamps):
        is_lo = 0 if wf.anchored else start
        is_hi = start + wf.in_sample_bars
        is_start, is_end = stamps[is_lo], stamps[is_hi]
        oos_end = stamps[oos_hi] if oos_hi < len(stamps) else stamps[-1] + step
        warm_is = stamps[max(0, is_lo - wf.warmup_bars)]
        warm_oos = stamps[max(0, is_hi - wf.warmup_bars)]
        chosen, is_metrics, eligible = _fit(env, warm_is, is_end, is_start)
        oos = env.run(chosen, warm_oos, oos_end, is_end)  # the unseen bars
        segments.append(oos)
        windows.append(
            WindowResult(
                len(windows) + 1, (is_start, is_end), (is_end, oos_end), chosen,
                is_metrics, _metrics(oos), len(grid), eligible,
            )
        )  # fmt: skip
        start += wf.out_of_sample_bars
    if not windows:
        raise ValueError("no walk-forward windows fit the data")
    curve = _stitch(segments, cfg.start_equity)
    trades = [t for seg in segments for t in seg.trades]
    stitched = compute_metrics(
        curve,
        trades,
        start_equity=cfg.start_equity,
        total_costs=sum((seg.costs.total for seg in segments), ZERO),
        ppy=periods_per_year(curve),
    )
    is_sharpes = [w.in_sample_metrics.sharpe for w in windows if w.in_sample_metrics.sharpe]
    oos_sharpes = [
        w.out_of_sample_metrics.sharpe for w in windows if w.out_of_sample_metrics.sharpe
    ]
    outcome = WalkForwardResult(
        windows,
        curve,
        trades,
        stitched,
        _mean(is_sharpes),
        _mean(oos_sharpes),
        warnings=sorted({w for seg in segments for w in seg.warnings}),
    )
    outcome.flags = _flags(outcome, strategy_cls.parameters())
    return outcome


def _stitch(
    segments: Sequence[BacktestResult], start_equity: Decimal
) -> list[tuple[datetime, Decimal]]:
    """Chain the out-of-sample curves, compounding each segment from where the last ended."""
    out: list[tuple[datetime, Decimal]] = []
    level = start_equity
    for seg in segments:
        if not seg.equity_curve:
            continue
        base = seg.equity_curve[0][1]
        for ts, equity in seg.equity_curve:
            if out and ts <= out[-1][0]:
                continue
            out.append((ts, level * equity / base))
        level = out[-1][1]
    return out


def _flags(result: WalkForwardResult, space: ParamSpace) -> list[str]:
    flags: list[str] = []
    eff = result.efficiency
    if result.stitched_metrics.total_return < 0:
        flags.append("out-of-sample return is negative")
    if eff is not None and eff < Decimal("0.5"):
        flags.append(
            f"out-of-sample Sharpe is only {eff:.0%} of in-sample (walk-forward efficiency)"
        )
    if result.mean_in_sample_sharpe is not None and result.mean_out_of_sample_sharpe is None:
        flags.append("out-of-sample Sharpe is undefined (too few trades)")
    if result.stitched_metrics.trades < 20:
        flags.append(
            f"only {result.stitched_metrics.trades} out-of-sample trades: too few to judge"
        )
    varying = [
        n
        for n in space
        if len({w.chosen[n] for w in result.windows}) > max(1, len(result.windows) // 2)
    ]
    if len(result.windows) >= 4 and varying:
        flags.append(
            "chosen parameters change from window to window: " + ", ".join(sorted(varying))
        )
    return flags
