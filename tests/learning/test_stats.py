"""Deflated Sharpe Ratio and Probability of Backtest Overfitting."""

from __future__ import annotations

import math
import random

import pytest

from bot.learning.stats import (
    deflated_sharpe_ratio,
    expected_max_sharpe,
    kurtosis,
    mean,
    pbo_cscv,
    sample_stdev,
    sharpe,
    skewness,
)


def noise(n: int, seed: int, drift: float = 0.0) -> list[float]:
    rng = random.Random(seed)
    return [drift + rng.gauss(0, 0.01) for _ in range(n)]


def test_basic_moments() -> None:
    xs = [1.0, 2.0, 3.0, 4.0]
    assert mean(xs) == 2.5 and sample_stdev([1.0]) is None and sample_stdev([2.0, 2.0]) is None
    assert sharpe([1.0, 1.0]) is None
    assert skewness([1.0, 2.0]) == 0.0 and kurtosis([1.0, 2.0]) == 3.0
    assert skewness([0.0, 0.0, 0.0, 10.0]) > 0
    assert kurtosis(noise(5000, 1)) == pytest.approx(3.0, abs=0.3)


def test_expected_max_sharpe_grows_with_the_number_of_trials() -> None:
    assert expected_max_sharpe(1, 0.01) == 0.0 and expected_max_sharpe(10, 0.0) == 0.0
    values = [expected_max_sharpe(n, 0.01) for n in (2, 10, 100, 1000)]
    assert values == sorted(values) and values[0] > 0


def test_a_real_edge_survives_deflation_but_a_lucky_winner_does_not() -> None:
    strong = noise(750, 3, drift=0.002)
    sr = sharpe(strong) or 0.0
    kw = {"n_obs": len(strong), "skew": skewness(strong), "kurt": kurtosis(strong)}
    few = deflated_sharpe_ratio(sr, n_trials=3, trial_sharpe_variance=0.0004, **kw)
    assert few > 0.95
    # the same observed Sharpe after searching 5000 parameter sets whose Sharpe ratios vary a lot
    many = deflated_sharpe_ratio(sr, n_trials=5000, trial_sharpe_variance=0.01, **kw)
    assert many < few and many < 0.5
    luck = noise(750, 4)
    best = max(sharpe(noise(750, s)) or 0.0 for s in range(100, 160))
    deflated = deflated_sharpe_ratio(
        best, n_trials=60, trial_sharpe_variance=0.0013, n_obs=750, skew=0.0, kurt=3.0
    )
    assert deflated < 0.95 and (sharpe(luck) or 0) < 0.1


def test_dsr_degenerate_inputs_are_zero() -> None:
    assert (
        deflated_sharpe_ratio(
            0.1, n_obs=2, skew=0.0, kurt=3.0, n_trials=5, trial_sharpe_variance=0.01
        )
        == 0.0
    )
    # an absurd skew/kurtosis combination makes the variance term non-positive
    assert (
        deflated_sharpe_ratio(
            2.0, n_obs=100, skew=5.0, kurt=1.0, n_trials=5, trial_sharpe_variance=0.01
        )
        == 0.0
    )


def test_pbo_is_high_for_pure_noise_and_low_when_one_trial_is_truly_better() -> None:
    pure_noise = [noise(400, seed) for seed in range(30)]
    result = pbo_cscv(pure_noise, slices=8)
    assert (
        result.splits == 70 and result.pbo > 0.4
    )  # noise has no persistent winner (complementary halves push it above one half)
    one_real = [noise(400, seed) for seed in range(29)] + [noise(400, 99, drift=0.004)]
    assert pbo_cscv(one_real, slices=8).pbo < 0.1


def test_pbo_flags_a_sharp_peak_that_does_not_persist() -> None:
    """The best in-sample trial earns its edge in one block only: it lands below the median elsewhere."""
    rng = random.Random(5)
    trials = [[rng.gauss(0, 0.01) for _ in range(400)] for _ in range(20)]
    spike = [rng.gauss(0, 0.01) for _ in range(400)]
    for i in range(50):  # one lucky burst in the first block only
        spike[i] += 0.05
    trials.append(spike)
    assert pbo_cscv(trials, slices=8).pbo > 0.3


def test_pbo_input_validation() -> None:
    with pytest.raises(ValueError, match="at least two"):
        pbo_cscv([[0.1] * 40])
    with pytest.raises(ValueError, match="same number"):
        pbo_cscv([[0.1] * 40, [0.1] * 30])
    with pytest.raises(ValueError, match="even"):
        pbo_cscv([[0.1] * 40, [0.2] * 40], slices=5)
    with pytest.raises(ValueError, match="not enough"):
        pbo_cscv([[0.1] * 10, [0.2] * 10], slices=8)


def test_pbo_is_deterministic() -> None:
    data = [noise(200, s) for s in range(10)]
    assert pbo_cscv(data) == pbo_cscv(data)
    assert math.isfinite(pbo_cscv(data).median_logit)
