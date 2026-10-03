"""Monte Carlo robustness analysis: how much of a result is the *order* it happened in?

Two resampling schemes, both seeded and reproducible:

* **trade bootstrap** — draw closed trades with replacement (each trade's net P&L as a fraction of
  starting equity) to build many alternative equity paths with the same number of trades;
* **block bootstrap** — resample blocks of consecutive per-bar returns, which preserves some of
  the autocorrelation a plain shuffle would destroy.

The output is a distribution (percentiles of final return and of maximum drawdown, probability of
loss, probability of breaching a drawdown limit).  It describes the strategy's *own* history; it is
not a forecast, and a strategy with a thin trade list produces a wide, honest cone.
"""

from __future__ import annotations

import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from itertools import pairwise

from bot.backtest.portfolio import ClosedTrade
from bot.core.decimals import ZERO

__all__ = ["MonteCarloResult", "block_bootstrap", "percentile", "trade_bootstrap"]

_ONE = Decimal(1)


@dataclass(frozen=True)
class MonteCarloResult:
    method: str
    runs: int
    median_return: Decimal
    p05_return: Decimal
    p95_return: Decimal
    median_max_drawdown: Decimal
    p95_max_drawdown: Decimal  # the drawdown exceeded in only 5 % of paths
    probability_of_loss: Decimal
    probability_of_breach: Decimal  # paths whose drawdown exceeds ``drawdown_limit``
    drawdown_limit: Decimal
    sample_size: int
    final_returns: tuple[Decimal, ...]  # sorted, for histograms

    @property
    def too_thin(self) -> bool:
        return self.sample_size < 30


def percentile(sorted_values: Sequence[Decimal], q: Decimal) -> Decimal:
    """Linear-interpolated percentile of an ascending list; ``q`` in [0, 1]."""
    if not sorted_values:
        raise ValueError("no values")
    pos = q * (len(sorted_values) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


def _path_stats(returns: Sequence[Decimal]) -> tuple[Decimal, Decimal]:
    equity = peak = _ONE
    worst = ZERO
    for r in returns:
        equity *= _ONE + r
        peak = max(peak, equity)
        worst = max(worst, (peak - equity) / peak)
    return equity - _ONE, worst


def _summarise(
    method: str,
    paths: list[tuple[Decimal, Decimal]],
    sample: int,
    drawdown_limit: Decimal,
) -> MonteCarloResult:
    finals = sorted(p[0] for p in paths)
    dds = sorted(p[1] for p in paths)
    n = Decimal(len(paths))
    return MonteCarloResult(
        method=method,
        runs=len(paths),
        median_return=percentile(finals, Decimal("0.5")),
        p05_return=percentile(finals, Decimal("0.05")),
        p95_return=percentile(finals, Decimal("0.95")),
        median_max_drawdown=percentile(dds, Decimal("0.5")),
        p95_max_drawdown=percentile(dds, Decimal("0.95")),
        probability_of_loss=Decimal(sum(1 for f in finals if f < 0)) / n,
        probability_of_breach=Decimal(sum(1 for d in dds if d > drawdown_limit)) / n,
        drawdown_limit=drawdown_limit,
        sample_size=sample,
        final_returns=tuple(finals),
    )


def trade_bootstrap(
    trades: Sequence[ClosedTrade],
    start_equity: Decimal,
    *,
    runs: int = 1000,
    seed: int = 11,
    drawdown_limit: Decimal = Decimal("0.12"),
) -> MonteCarloResult:
    """Resample trades (with replacement), each as a fraction of ``start_equity``."""
    if not trades:
        raise ValueError("no trades to resample")
    fractions = [t.pnl_base / start_equity for t in trades]
    rng = random.Random(seed)
    paths = [_path_stats(rng.choices(fractions, k=len(fractions))) for _ in range(runs)]
    return _summarise("trade bootstrap", paths, len(trades), drawdown_limit)


def block_bootstrap(
    curve: Sequence[tuple[datetime, Decimal]],
    *,
    runs: int = 1000,
    block: int = 10,
    seed: int = 12,
    drawdown_limit: Decimal = Decimal("0.12"),
) -> MonteCarloResult:
    """Resample blocks of consecutive per-bar returns of the equity curve."""
    rets = [(b[1] - a[1]) / a[1] for a, b in pairwise(curve) if a[1] > 0]
    if len(rets) < block * 2:
        raise ValueError("equity curve too short for a block bootstrap")
    rng = random.Random(seed)
    n = len(rets)
    paths = []
    for _ in range(runs):
        sample: list[Decimal] = []
        while len(sample) < n:
            i = rng.randrange(0, n - block + 1)
            sample.extend(rets[i : i + block])
        paths.append(_path_stats(sample[:n]))
    return _summarise("block bootstrap", paths, n, drawdown_limit)
