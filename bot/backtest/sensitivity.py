"""Parameter sensitivity: a grid of one objective over two parameters (for the heatmap).

A strategy whose result collapses when a parameter moves one step is fitted to noise.  The report
shows the whole surface so a lone bright cell is not mistaken for an edge.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal

from bot.backtest.engine import BacktestConfig
from bot.backtest.metrics import PerformanceMetrics, compute_metrics
from bot.backtest.walkforward import Objective, run_backtest, sharpe_objective
from bot.core.instruments import InstrumentSpec
from bot.core.market import Bar
from bot.markets import RulePackRegistry
from bot.strategies.base import Strategy

__all__ = ["SensitivityGrid", "sensitivity_grid"]


@dataclass(frozen=True)
class SensitivityGrid:
    x_name: str
    y_name: str
    x_values: tuple[Decimal, ...]
    y_values: tuple[Decimal, ...]
    values: tuple[tuple[Decimal | None, ...], ...]  # values[y][x]
    objective_name: str
    baseline: tuple[Decimal, Decimal]

    @property
    def stability(self) -> Decimal | None:
        """Share of cells with a positive objective: a crude plateau-versus-spike score."""
        cells = [v for row in self.values for v in row if v is not None]
        return Decimal(sum(1 for v in cells if v > 0)) / len(cells) if cells else None


def _factory(cls: type[Strategy], params: dict[str, Decimal]) -> Callable[[], Strategy]:
    def make() -> Strategy:
        return cls(params)

    return make


def sensitivity_grid(
    registry: RulePackRegistry,
    specs: Sequence[InstrumentSpec],
    strategy_cls: type[Strategy],
    bars: Mapping[str, Sequence[Bar]],
    *,
    x: str,
    y: str,
    config: BacktestConfig | None = None,
    objective: Objective = sharpe_objective,
    objective_name: str = "Sharpe",
    max_steps: int = 7,
) -> SensitivityGrid:
    space = strategy_cls.parameters()
    xs, ys = space[x].grid(), space[y].grid()
    xs = xs[:: max(1, len(xs) // max_steps)] if len(xs) > max_steps else xs
    ys = ys[:: max(1, len(ys) // max_steps)] if len(ys) > max_steps else ys
    cfg = config or BacktestConfig()
    rows: list[tuple[Decimal | None, ...]] = []
    for yv in ys:
        row: list[Decimal | None] = []
        for xv in xs:
            factory = _factory(strategy_cls, {x: xv, y: yv})
            result = run_backtest(registry, specs, factory, bars, cfg)
            metrics: PerformanceMetrics = compute_metrics(
                result.equity_curve, result.trades, start_equity=result.start_equity,
                total_costs=result.costs.total, bars_in_market=result.bars_in_market,
            )  # fmt: skip
            row.append(objective(metrics))
        rows.append(tuple(row))
    return SensitivityGrid(
        x,
        y,
        tuple(xs),
        tuple(ys),
        tuple(rows),
        objective_name,
        (space[x].default, space[y].default),
    )
