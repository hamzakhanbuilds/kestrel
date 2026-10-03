"""Statistics for judging a search over many parameter sets: Deflated Sharpe Ratio and Probability of Backtest Overfitting.

These are ratios of random quantities, so they use floats internally; nothing here produces money.  References: Bailey and
Lopez de Prado, "The Deflated Sharpe Ratio" (2014) and Bailey, Borwein, Lopez de Prado and Zhu, "The Probability of Backtest
Overfitting" (2017, combinatorially symmetric cross-validation).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import combinations
from statistics import NormalDist

__all__ = [
    "PboResult",
    "deflated_sharpe_ratio",
    "expected_max_sharpe",
    "kurtosis",
    "mean",
    "pbo_cscv",
    "sample_stdev",
    "sharpe",
    "skewness",
]

_EULER = 0.5772156649015329
_NORMAL = NormalDist()


def mean(xs: Sequence[float]) -> float:
    return sum(xs) / len(xs)


def sample_stdev(xs: Sequence[float]) -> float | None:
    if len(xs) < 2:
        return None
    m = mean(xs)
    var = sum((x - m) ** 2 for x in xs) / (len(xs) - 1)
    return math.sqrt(var) if var > 0 else None


def sharpe(xs: Sequence[float]) -> float | None:
    """Per-period Sharpe ratio (not annualised); ``None`` when undefined."""
    sd = sample_stdev(xs)
    return None if sd is None else mean(xs) / sd


def skewness(xs: Sequence[float]) -> float:
    n = len(xs)
    if n < 3:
        return 0.0
    m = mean(xs)
    m2 = sum((x - m) ** 2 for x in xs) / n
    if m2 == 0:
        return 0.0
    return sum((x - m) ** 3 for x in xs) / n / m2**1.5


def kurtosis(xs: Sequence[float]) -> float:
    """Non-excess kurtosis (3 for a normal distribution)."""
    n = len(xs)
    if n < 4:
        return 3.0
    m = mean(xs)
    m2 = sum((x - m) ** 2 for x in xs) / n
    if m2 == 0:
        return 3.0
    return sum((x - m) ** 4 for x in xs) / n / m2**2


def expected_max_sharpe(n_trials: int, trial_sharpe_variance: float) -> float:
    """The Sharpe ratio the best of ``n_trials`` pure-noise strategies is expected to show (SR0)."""
    if n_trials <= 1 or trial_sharpe_variance <= 0:
        return 0.0
    return math.sqrt(trial_sharpe_variance) * (
        (1 - _EULER) * _NORMAL.inv_cdf(1 - 1 / n_trials)
        + _EULER * _NORMAL.inv_cdf(1 - 1 / (n_trials * math.e))
    )


def deflated_sharpe_ratio(
    observed_sharpe: float,
    *,
    n_obs: int,
    skew: float,
    kurt: float,
    n_trials: int,
    trial_sharpe_variance: float,
) -> float:
    """Probability that the true Sharpe ratio is above zero after accounting for the search (0..1).

    ``observed_sharpe`` is per period, from ``n_obs`` observations; ``n_trials`` is how many parameter sets were tried and
    ``trial_sharpe_variance`` the variance of their Sharpe ratios.  A value below ~0.95 means the winner is not distinguishable
    from the best of that many random strategies.
    """
    if n_obs < 3:
        return 0.0
    sr0 = expected_max_sharpe(n_trials, trial_sharpe_variance)
    denominator = 1 - skew * observed_sharpe + (kurt - 1) / 4 * observed_sharpe**2
    if denominator <= 0:
        return 0.0
    z = (observed_sharpe - sr0) * math.sqrt(n_obs - 1) / math.sqrt(denominator)
    return _NORMAL.cdf(z)


@dataclass(frozen=True)
class PboResult:
    pbo: float  # probability the in-sample winner lands in the bottom half out of sample
    splits: int
    median_logit: float


def pbo_cscv(returns: Sequence[Sequence[float]], slices: int = 8) -> PboResult:
    """Probability of Backtest Overfitting by combinatorially symmetric cross-validation.

    ``returns[i]`` is trial ``i``'s return series; all series must have the same length.  The time axis is cut into ``slices``
    blocks; for every way of choosing half the blocks as "in-sample", the trial with the best in-sample Sharpe is looked up
    among the remaining blocks.  PBO is the share of splits where it ranks at or below the median.
    """
    n_trials = len(returns)
    if n_trials < 2:
        raise ValueError("PBO needs at least two trials")
    length = len(returns[0])
    if any(len(r) != length for r in returns):
        raise ValueError("all trials must have the same number of observations")
    if slices < 2 or slices % 2:
        raise ValueError("slices must be an even number >= 2")
    size = length // slices
    if size < 2:
        raise ValueError("not enough observations for that many slices")
    # per trial, per slice: (n, sum, sum of squares)
    agg = [
        [
            (
                size,
                sum(r[s * size : (s + 1) * size]),
                sum(x * x for x in r[s * size : (s + 1) * size]),
            )
            for s in range(slices)
        ]
        for r in returns
    ]

    def score(trial: int, blocks: Sequence[int]) -> float:
        n = sum(agg[trial][b][0] for b in blocks)
        total = sum(agg[trial][b][1] for b in blocks)
        squares = sum(agg[trial][b][2] for b in blocks)
        var = (squares - total * total / n) / (n - 1)
        return total / n / math.sqrt(var) if var > 1e-18 else 0.0

    logits: list[float] = []
    for in_blocks in combinations(range(slices), slices // 2):
        out_blocks = [b for b in range(slices) if b not in in_blocks]
        best = max(range(n_trials), key=lambda t: score(t, in_blocks))
        oos = [score(t, out_blocks) for t in range(n_trials)]
        below = sum(1 for v in oos if v < oos[best])
        ties = sum(1 for v in oos if v == oos[best]) - 1
        rank = (below + ties / 2 + 1) / (n_trials + 1)  # relative rank, strictly inside (0, 1)
        logits.append(math.log(rank / (1 - rank)))
    ordered = sorted(logits)
    mid = len(ordered) // 2
    median = ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2
    return PboResult(sum(1 for lam in logits if lam <= 0) / len(logits), len(logits), median)
