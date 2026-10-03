"""Allocation (C.3): Thompson sampling with cap, floor, weekly change limit, correlation penalty; multipliers only reduce."""

from __future__ import annotations

import random
from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from bot.learning.allocation import (
    AllocationConfig,
    Observation,
    ThompsonAllocator,
    pairwise_correlation,
    project_box_simplex,
    rewards_from_trades,
)
from tests.learning.helpers import trade

DAY = date(2026, 1, 5)


def obs(strategy: str, rewards: list[float], regime: str = "trend_low_vol") -> list[Observation]:
    return [
        Observation(strategy, regime, DAY - timedelta(days=i), r) for i, r in enumerate(rewards)
    ]


def gaussian(mu: float, n: int, seed: int) -> list[float]:
    rng = random.Random(seed)
    return [rng.gauss(mu, 1.0) for _ in range(n)]


def test_the_better_strategy_gets_more_weight_and_weights_sum_to_one() -> None:
    data = (
        obs("good", gaussian(0.6, 80, 1))
        + obs("bad", gaussian(-0.3, 80, 2))
        + obs("flat", gaussian(0.0, 80, 3))
    )
    result = ThompsonAllocator(AllocationConfig(cap=0.8)).allocate(
        ["good", "bad", "flat"], "trend_low_vol", data, as_of=DAY
    )
    assert sum(result.weights.values()) == pytest.approx(D(1), abs=D("0.00001"))
    assert result.weights["good"] > result.weights["flat"] > result.weights["bad"]
    assert result.multipliers["good"] == D(1)


def test_multipliers_are_never_above_one_and_never_zero() -> None:
    data = obs("a", gaussian(2.0, 60, 4)) + obs("b", gaussian(-2.0, 60, 5))
    result = ThompsonAllocator().allocate(["a", "b"], "trend_low_vol", data, as_of=DAY)
    assert all(D(0) < m <= D(1) for m in result.multipliers.values())


def test_cap_and_floor_are_hard_constraints() -> None:
    data = (
        obs("a", gaussian(3.0, 200, 6))
        + obs("b", gaussian(-3.0, 200, 7))
        + obs("c", gaussian(-3.0, 200, 8))
    )
    config = AllocationConfig(cap=0.5, floor=0.1)
    result = ThompsonAllocator(config).allocate(["a", "b", "c"], "trend_low_vol", data, as_of=DAY)
    assert max(result.weights.values()) <= D("0.5") + D("0.000001")
    assert min(result.weights.values()) >= D("0.1") - D("0.000001")


def test_cap_below_an_equal_split_is_adjusted_not_failed() -> None:
    result = ThompsonAllocator(AllocationConfig(cap=0.2, floor=0.05)).allocate(
        ["a", "b"], "r", [], as_of=DAY
    )
    assert result.weights == {"a": D("0.5"), "b": D("0.5")} and any(
        "adjusted" in n for n in result.notes
    )


def test_with_no_data_the_split_is_even() -> None:
    result = ThompsonAllocator().allocate(["a", "b", "c", "d"], "unseen", [], as_of=DAY)
    assert all(abs(w - D("0.25")) <= D("0.2") for w in result.weights.values())
    assert sum(result.weights.values()) == pytest.approx(D(1), abs=D("0.00001"))


def test_same_inputs_same_day_give_identical_weights() -> None:
    data = obs("a", gaussian(0.5, 50, 9)) + obs("b", gaussian(0.1, 50, 10))
    alloc = ThompsonAllocator()
    assert alloc.allocate(["a", "b"], "r", data, as_of=DAY) == alloc.allocate(
        ["a", "b"], "r", data, as_of=DAY
    )


def test_the_weekly_change_limit_holds_against_the_previous_weights() -> None:
    data = obs("a", gaussian(3.0, 200, 11)) + obs("b", gaussian(-3.0, 200, 12))
    previous = {"a": D("0.5"), "b": D("0.5")}
    config = AllocationConfig(cap=0.9, floor=0.05, max_weekly_change=0.10)
    week_later = ThompsonAllocator(config).allocate(
        ["a", "b"],
        "trend_low_vol",
        data,
        as_of=DAY,
        previous=previous,
        previous_as_of=DAY - timedelta(days=7),
    )
    assert week_later.weights["a"] <= D("0.6") + D("0.000001") and week_later.weights["b"] >= D(
        "0.4"
    ) - D("0.000001")
    two_days = ThompsonAllocator(config).allocate(
        ["a", "b"],
        "trend_low_vol",
        data,
        as_of=DAY,
        previous=previous,
        previous_as_of=DAY - timedelta(days=2),
    )
    assert abs(two_days.weights["a"] - D("0.5")) <= D("0.0286") + D(
        "0.00001"
    )  # 10 % x 2/7 of a week
    same_day = ThompsonAllocator(config).allocate(
        ["a", "b"], "trend_low_vol", data, as_of=DAY, previous=previous, previous_as_of=DAY
    )
    assert same_day.weights == previous and any("unchanged" in n for n in same_day.notes)


def test_an_infeasible_change_limit_is_relaxed_and_says_so() -> None:
    data = (
        obs("a", gaussian(1.0, 50, 13))
        + obs("b", gaussian(0.0, 50, 14))
        + obs("c", gaussian(0.0, 50, 15))
    )
    previous = {
        "a": D("0.1"),
        "b": D("0.1"),
        "c": D("0.1"),
    }  # does not sum to 1: the limit alone cannot be satisfied
    result = ThompsonAllocator(AllocationConfig(cap=0.9)).allocate(
        ["a", "b", "c"],
        "r",
        data,
        as_of=DAY,
        previous=previous,
        previous_as_of=DAY - timedelta(days=7),
    )
    assert any("relaxed" in n for n in result.notes)
    assert sum(result.weights.values()) == pytest.approx(D(1), abs=D("0.00001"))


def test_correlated_strategies_share_the_weight() -> None:
    data = (
        obs("a", gaussian(0.5, 100, 16))
        + obs("a_twin", gaussian(0.45, 100, 17))
        + obs("c", gaussian(0.4, 100, 18))
    )
    config = AllocationConfig(cap=0.9, floor=0.02, correlation_penalty=1.0)

    def corr(x: str, y: str) -> float | None:
        return 0.95 if {x, y} == {"a", "a_twin"} else 0.0

    plain = ThompsonAllocator(config).allocate(
        ["a", "a_twin", "c"], "trend_low_vol", data, as_of=DAY
    )
    penalised = ThompsonAllocator(config).allocate(
        ["a", "a_twin", "c"], "trend_low_vol", data, as_of=DAY, correlation=corr
    )
    weaker = min(("a", "a_twin"), key=lambda s: plain.weights[s])
    assert (
        penalised.weights[weaker] < plain.weights[weaker]
        and penalised.weights["c"] > plain.weights["c"]
    )
    assert any("correlation" in n for n in penalised.notes)


def test_thin_regime_cells_fall_back_to_the_whole_history() -> None:
    data = obs("a", gaussian(1.0, 60, 19), regime="range_low_vol") + obs(
        "b", gaussian(-1.0, 60, 20), regime="range_low_vol"
    )
    result = ThompsonAllocator(AllocationConfig(cap=0.9)).allocate(
        ["a", "b"], "trend_high_vol", data, as_of=DAY
    )
    assert (
        result.weights["a"] > result.weights["b"]
    )  # no observations in this regime: history of the strategy is used


def test_rewards_are_normalised_by_each_strategys_average_loss() -> None:
    trades = [
        trade("big", pnl="1000", day=1),
        trade("big", pnl="-500", day=2),
        trade("small", pnl="10", day=3),
        trade("small", pnl="-5", day=4),
        trade("flat", pnl="0", day=5),
    ]
    rewards = {(o.strategy_id, o.reward) for o in rewards_from_trades(trades)}
    assert rewards == {
        ("big", 2.0),
        ("big", -1.0),
        ("small", 2.0),
        ("small", -1.0),
    }  # break-even-only strategy: no signal
    only_wins = rewards_from_trades([trade("w", pnl="30", day=1), trade("w", pnl="10", day=2)])
    assert [o.reward for o in only_wins] == [1.5, 0.5]


def test_pairwise_correlation_needs_shared_days() -> None:
    days = [DAY + timedelta(days=i) for i in range(20)]
    series = {
        "a": {d: float(i) for i, d in enumerate(days)},
        "b": {d: float(i) * 2 for i, d in enumerate(days)},
        "c": {d: float(-i) for i, d in enumerate(days)},
        "flat": dict.fromkeys(days, 1.0),
        "short": {days[0]: 1.0},
    }
    corr = pairwise_correlation(series)
    assert corr("a", "b") == pytest.approx(1.0) and corr("a", "c") == pytest.approx(-1.0)
    assert corr("a", "flat") is None and corr("a", "short") is None and corr("a", "missing") is None


def test_projection_validates_feasibility() -> None:
    assert project_box_simplex(
        {"a": 0.9, "b": 0.1}, {"a": 0.0, "b": 0.0}, {"a": 0.6, "b": 0.6}
    ) == pytest.approx({"a": 0.6, "b": 0.4})
    with pytest.raises(ValueError):
        project_box_simplex({"a": 0.5, "b": 0.5}, {"a": 0.6, "b": 0.6}, {"a": 1.0, "b": 1.0})
    with pytest.raises(ValueError):
        project_box_simplex({"a": 0.5, "b": 0.5}, {"a": 0.0, "b": 0.0}, {"a": 0.3, "b": 0.3})


def test_config_validation_and_empty_input() -> None:
    with pytest.raises(ValueError):
        AllocationConfig(floor=0.6, cap=0.5)
    with pytest.raises(ValueError):
        AllocationConfig(draws=10)
    with pytest.raises(ValueError, match="no strategies"):
        ThompsonAllocator().allocate([], "r", [], as_of=DAY)


def test_negative_after_cost_expectancy_is_downweighted_and_flagged() -> None:
    """G-05 (SPEC §2): whatever the bandit made of it, a strategy losing money after costs over its
    last N trades gets a smaller size and a flag; a profitable one is untouched."""
    from datetime import date  # noqa: PLC0415
    from decimal import Decimal as D  # noqa: PLC0415

    from bot.learning.allocation import (  # noqa: PLC0415
        AllocationConfig,
        AllocationResult,
        downweight_negative_expectancy,
    )
    from tests.learning.helpers import trade  # noqa: PLC0415

    trades = [trade("loser", pnl="-5", day=d) for d in range(12)]
    trades += [trade("winner", pnl="8", day=d) for d in range(12)]
    trades += [trade("young", pnl="-9", day=d) for d in range(3)]  # too few trades to judge
    base = AllocationResult(
        date(2026, 10, 1),
        "trend",
        {"loser": D("0.4"), "winner": D("0.4"), "young": D("0.2")},
        {"loser": D(1), "winner": D(1), "young": D("0.5")},
    )
    cfg = AllocationConfig(expectancy_window=30, expectancy_min_trades=10)
    out = downweight_negative_expectancy(base, trades, cfg)
    assert out.multipliers == {"loser": D("0.5"), "winner": D(1), "young": D("0.5")}
    assert set(out.flags) == {"loser"} and "negative after-cost expectancy" in out.flags["loser"]
    assert out.weights == base.weights  # only the size multiplier changes
    assert downweight_negative_expectancy(base, [], cfg) is base
