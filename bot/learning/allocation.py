"""Allocation between strategies (TASK 4 C.3): a Thompson-sampling bandit conditioned on the regime.

Reward of one trade: its net P&L (after costs) divided by the strategy's own average losing trade (its "R"), so strategies of any
size are comparable and a strategy that has never lost is scaled by its average absolute P&L.  For each strategy in the current
regime the posterior of its mean reward is Normal; the weight is the strategy's average rank score over many Thompson draws (the best draw earns the most points, the worst none).  Constraints are applied afterwards, in this order of authority:

1. a **per-strategy cap** and a **minimum floor** (hard);
2. a **correlation penalty** that shrinks the weaker of two strategies whose daily P&L moves together;
3. a **maximum change per week** against the previous weights (relaxed only if it would make the constraints infeasible, and
   the result says so).

The output is a **size multiplier in (0, 1]**: the best strategy keeps full size and the others are scaled down relative to it.
Multipliers can only reduce size; the Risk Engine itself rejects anything above 1 (tested).  The allocator never touches limits.

**Negative expectancy (SPEC §2).**  A strategy whose after-cost expectancy over its last ``expectancy_window`` trades (at least
``expectancy_min_trades`` of them) is negative is *downweighted* (its multiplier is multiplied by ``negative_expectancy_factor``)
and *flagged* (``AllocationResult.flags``), whatever the bandit made of it.  Pausing or demoting it stays with the promotion
pipeline and the customer.
"""

from __future__ import annotations

import math
import random
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from bot.core.journal.records import TradeRecord
from bot.learning.stats import mean, sample_stdev

__all__ = [
    "AllocationConfig",
    "AllocationResult",
    "Observation",
    "ThompsonAllocator",
    "downweight_negative_expectancy",
    "negative_expectancy",
    "pairwise_correlation",
    "project_box_simplex",
    "rewards_from_trades",
]

_D = Decimal


@dataclass(frozen=True)
class AllocationConfig:
    cap: float = 0.5
    floor: float = 0.05
    max_weekly_change: float = 0.10
    correlation_threshold: float = 0.7
    correlation_penalty: float = 0.5
    prior_strength: float = (
        5.0  # pseudo-observations of a zero-mean prior: little data keeps the weights near equal
    )
    prior_stdev: float = 1.0
    min_observations: int = (
        5  # below this a (strategy, regime) cell falls back to the strategy's all-regime history
    )
    draws: int = 400
    seed: int = 11
    expectancy_window: int = 30  # last N trades judged for negative after-cost expectancy
    expectancy_min_trades: int = 10
    negative_expectancy_factor: float = 0.5

    def __post_init__(self) -> None:
        if not 0 <= self.floor <= self.cap <= 1:
            raise ValueError("need 0 <= floor <= cap <= 1")
        if self.max_weekly_change <= 0 or self.draws < 50:
            raise ValueError("max_weekly_change must be positive and draws >= 50")
        if not 0 < self.negative_expectancy_factor <= 1 or self.expectancy_min_trades < 1:
            raise ValueError("negative_expectancy_factor must be in (0, 1], min trades >= 1")


@dataclass(frozen=True)
class Observation:
    strategy_id: str
    regime: str
    day: date
    reward: float


@dataclass(frozen=True)
class AllocationResult:
    as_of: date
    regime: str
    weights: dict[str, Decimal]  # sum to 1
    multipliers: dict[str, Decimal]  # in (0, 1]; what the Risk Engine's allocator weight receives
    notes: tuple[str, ...] = field(default=())
    flags: dict[str, str] = field(default_factory=dict)  # strategy -> why it was downweighted


def rewards_from_trades(trades: Sequence[TradeRecord]) -> list[Observation]:
    """Per-trade rewards in units of each strategy's average loss (after costs)."""
    by_strategy: dict[str, list[TradeRecord]] = defaultdict(list)
    for t in trades:
        by_strategy[t.strategy_id].append(t)
    out: list[Observation] = []
    for strategy, items in by_strategy.items():
        losses = [-float(t.pnl_base.amount) for t in items if t.pnl_base.amount < 0]
        unit = mean(losses) if losses else mean([abs(float(t.pnl_base.amount)) for t in items])
        if unit <= 0:
            continue  # nothing but break-even trades: no information
        out.extend(
            Observation(
                strategy,
                t.regime_label or "unknown",
                t.closed_at.date(),
                float(t.pnl_base.amount) / unit,
            )
            for t in items
        )
    return out


def negative_expectancy(
    trades: Sequence[TradeRecord], strategy: str, *, window: int, min_trades: int
) -> Decimal | None:
    """The strategy's after-cost expectancy over its last ``window`` trades, if it is negative."""
    mine = sorted((t for t in trades if t.strategy_id == strategy), key=lambda t: t.closed_at)
    recent = mine[-window:]
    if len(recent) < min_trades:
        return None
    expectancy = sum((t.pnl_base.amount for t in recent), _D(0)) / len(recent)
    return expectancy if expectancy < 0 else None


def downweight_negative_expectancy(
    result: AllocationResult, trades: Sequence[TradeRecord], config: AllocationConfig
) -> AllocationResult:
    """SPEC §2: cut the size of, and flag, every strategy losing money after costs lately."""
    multipliers, flags = dict(result.multipliers), dict(result.flags)
    factor = _D(str(config.negative_expectancy_factor))
    for strategy, current in list(multipliers.items()):
        expectancy = negative_expectancy(
            trades,
            strategy,
            window=config.expectancy_window,
            min_trades=config.expectancy_min_trades,
        )
        if expectancy is None:
            continue
        multipliers[strategy] = max(_D("0.000001"), current * factor)
        flags[strategy] = (
            f"negative after-cost expectancy {expectancy:.2f} per trade over its last "
            f"{min(config.expectancy_window, sum(1 for t in trades if t.strategy_id == strategy))} "
            f"trades: size x{factor}"
        )
    if not flags:
        return result
    return AllocationResult(
        result.as_of,
        result.regime,
        result.weights,
        multipliers,
        result.notes + tuple(f"{s} downweighted" for s in flags if s not in result.flags),
        flags,
    )


def project_box_simplex(
    weights: Mapping[str, float], lows: Mapping[str, float], highs: Mapping[str, float]
) -> dict[str, float]:
    """The closest weights summing to 1 inside ``[lows, highs]`` (water-filling).  Raises if no such weights exist."""
    names = list(weights)
    if sum(lows[n] for n in names) > 1 + 1e-12 or sum(highs[n] for n in names) < 1 - 1e-12:
        raise ValueError("the bounds cannot sum to 1")
    result = {n: min(max(weights[n], lows[n]), highs[n]) for n in names}
    for _ in range(100):
        gap = 1.0 - sum(result.values())
        if abs(gap) < 1e-12:
            break
        room = [
            n
            for n in names
            if (result[n] < highs[n] - 1e-15 if gap > 0 else result[n] > lows[n] + 1e-15)
        ]
        if not room:
            break
        total = sum(max(weights[n], 1e-9) for n in room)
        for n in room:
            share = gap * max(weights[n], 1e-9) / total
            result[n] = min(max(result[n] + share, lows[n]), highs[n])
    return result


class ThompsonAllocator:
    def __init__(self, config: AllocationConfig | None = None) -> None:
        self.config = config or AllocationConfig()

    # ------------------------------------------------------------------ posterior
    def _posterior(self, rewards: Sequence[float]) -> tuple[float, float]:
        """Mean and standard deviation of the posterior over a strategy's mean reward.

        The mean is shrunk towards a zero-mean prior worth ``prior_strength`` observations; the spread blends the prior's with the
        sample's, so a strategy with little history stays uncertain (and is explored) rather than looking certain.
        """
        c = self.config
        n = len(rewards)
        sample_sd = sample_stdev(rewards) if n >= 2 else None
        if sample_sd is None:
            spread = c.prior_stdev
        else:
            spread = math.sqrt(
                (c.prior_strength * c.prior_stdev**2 + (n - 1) * sample_sd**2)
                / (c.prior_strength + n - 1)
            )
        return sum(rewards) / (n + c.prior_strength), spread / math.sqrt(n + c.prior_strength)

    def _cell(self, strategy: str, regime: str, obs: Sequence[Observation]) -> list[float]:
        in_regime = [o.reward for o in obs if o.strategy_id == strategy and o.regime == regime]
        if len(in_regime) >= self.config.min_observations:
            return in_regime
        return [
            o.reward for o in obs if o.strategy_id == strategy
        ]  # thin cell: use the whole history (still shrunk)

    # ------------------------------------------------------------------ allocation
    def allocate(
        self,
        strategies: Sequence[str],
        regime: str,
        observations: Sequence[Observation],
        *,
        as_of: date,
        previous: Mapping[str, Decimal] | None = None,
        previous_as_of: date | None = None,
        correlation: Callable[[str, str], float | None] | None = None,
    ) -> AllocationResult:
        names = list(dict.fromkeys(strategies))
        if not names:
            raise ValueError("no strategies to allocate between")
        c = self.config
        notes: list[str] = []
        cap = max(c.cap, 1 / len(names))  # a cap below an equal split is infeasible
        floor = min(c.floor, 1 / len(names))
        if cap != c.cap or floor != c.floor:
            notes.append("cap/floor adjusted to the number of strategies")
        rng = random.Random(f"{c.seed}:{as_of.isoformat()}:{regime}")
        posteriors = {s: self._posterior(self._cell(s, regime, observations)) for s in names}
        score = dict.fromkeys(names, 0.0)
        pairs = len(names) * (len(names) - 1) / 2 or 1.0
        for _ in range(c.draws):
            draws = {s: rng.gauss(*posteriors[s]) for s in names}
            ordered = sorted(names, key=lambda s: (draws[s], s))  # worst first
            for rank, s in enumerate(ordered):
                score[s] += (
                    rank / pairs / c.draws
                )  # the best of n draws earns n-1 points, the worst none
        # Rank scores keep the ordering informative for strategies that rarely win a draw; the equal-split part stops one
        # lucky cell from starving the others.
        raw = {s: 0.7 * score[s] + 0.3 / len(names) for s in names}
        if correlation is not None and len(names) > 1:
            raw = self._penalise_correlated(raw, correlation, notes)
        total = sum(raw.values())
        raw = {s: v / total for s, v in raw.items()}
        lows = dict.fromkeys(names, floor)
        highs = dict.fromkeys(names, cap)
        prev = {s: float(previous[s]) for s in names if previous and s in previous}
        if len(prev) == len(names) and previous_as_of is not None and as_of > previous_as_of:
            allowed = c.max_weekly_change * min(1.0, (as_of - previous_as_of).days / 7)
            for _ in range(20):
                lo = {s: max(floor, prev[s] - allowed) for s in names}
                hi = {s: min(cap, prev[s] + allowed) for s in names}
                if sum(lo.values()) <= 1 <= sum(hi.values()):
                    lows, highs = lo, hi
                    break
                allowed *= 1.5
                notes.append("weekly change limit relaxed to stay feasible")
        elif len(prev) == len(names) and previous_as_of is not None and as_of <= previous_as_of:
            notes.append("allocation unchanged: nothing newer than the previous allocation")
            weights = {s: prev[s] for s in names}
            return self._result(as_of, regime, weights, notes)
        weights = project_box_simplex(raw, lows, highs)
        return self._result(as_of, regime, weights, notes)

    def _penalise_correlated(
        self,
        raw: dict[str, float],
        correlation: Callable[[str, str], float | None],
        notes: list[str],
    ) -> dict[str, float]:
        c = self.config
        out = dict(raw)
        names = sorted(raw, key=lambda s: (-raw[s], s))
        for i, strong in enumerate(names):
            for weak in names[i + 1 :]:
                rho = correlation(strong, weak)
                if rho is not None and rho > c.correlation_threshold:
                    factor = 1 - c.correlation_penalty * (rho - c.correlation_threshold) / (
                        1 - c.correlation_threshold
                    )
                    out[weak] *= max(factor, 0.0)
                    notes.append(f"{weak} reduced: correlation {rho:.2f} with {strong}")
        return out

    @staticmethod
    def _result(
        as_of: date, regime: str, weights: Mapping[str, float], notes: Sequence[str]
    ) -> AllocationResult:
        top = max(weights.values())
        exact = {s: _D(str(round(w, 6))) for s, w in weights.items()}
        multipliers = {s: min(_D(1), _D(str(round(w / top, 6)))) for s, w in weights.items()}
        for s, m in multipliers.items():
            if m <= 0:
                multipliers[s] = _D(
                    "0.000001"
                )  # never zero: a zero weight is a pause, which is a human decision
        return AllocationResult(as_of, regime, exact, multipliers, tuple(notes))


def pairwise_correlation(
    series: Mapping[str, Mapping[date, float]],
) -> Callable[[str, str], float | None]:
    """Correlation of two strategies' daily P&L over the days both traded (``None`` below 10 shared days)."""

    def corr(a: str, b: str) -> float | None:
        shared = sorted(set(series.get(a, {})) & set(series.get(b, {})))
        if len(shared) < 10:
            return None
        xs, ys = [series[a][d] for d in shared], [series[b][d] for d in shared]
        mx, my = mean(xs), mean(ys)
        sx, sy = (
            math.sqrt(sum((x - mx) ** 2 for x in xs)),
            math.sqrt(sum((y - my) ** 2 for y in ys)),
        )
        if sx == 0 or sy == 0:
            return None
        return sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / (sx * sy)

    return corr
