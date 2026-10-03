"""Indicators against values worked out by hand."""

from __future__ import annotations

from decimal import Decimal as D

from bot.strategies import indicators as ind
from tests.strategies.fake import make_bars

px = [D(x) for x in (10, 11, 12, 13, 14, 15)]


def test_moving_averages_and_short_history() -> None:
    assert ind.sma(px, 3) == D(14)
    assert ind.sma(px, 7) is None and ind.sma(px, 0) is None
    assert ind.ema([D(2), D(4), D(6)], 3) == D(4)  # seeded with the SMA
    # one step past the seed: alpha = 2/(3+1) = 0.5 -> 0.5*8 + 0.5*4 = 6
    assert ind.ema([D(2), D(4), D(6), D(8)], 3) == D(6)
    assert ind.ema(px, 9) is None


def test_stdev_is_the_sample_deviation() -> None:
    sd = ind.stdev([D(2), D(4), D(4), D(4), D(5), D(5), D(7), D(9)], 8)
    assert sd is not None and abs(sd - D("2.138089935299395")) < D("1e-12")
    assert ind.stdev([D(1)], 2) is None and ind.stdev([D(5)] * 5, 5) == 0


def test_true_range_atr_and_donchian() -> None:
    bars = make_bars("X", [100, 102, 101, 105], spread="1")
    trs = ind.true_ranges(bars)
    assert trs[0] == D(2)  # first bar: high - low only
    assert trs[1] == D(4)  # gap from previous close counts: high 103 vs close 100 (and low 99)
    assert ind.atr(bars, 3) is not None and ind.atr(bars, 4) is None
    low, high = ind.donchian(bars, 3) or (None, None)
    assert (low, high) == (min(b.low for b in bars[-3:]), max(b.high for b in bars[-3:]))
    assert ind.donchian(bars, 9) is None


def test_atr_is_wilder_smoothed() -> None:
    bars = make_bars("X", [100, 101, 102, 103, 104], spread="0.5")
    first = ind.atr(bars[:4], 3)
    assert first is not None
    full = ind.atr(bars, 3)
    trs = ind.true_ranges(bars)[1:]
    assert full == (first * 2 + trs[3]) / 3


def test_rsi_extremes_and_midpoint() -> None:
    assert ind.rsi([D(x) for x in range(1, 20)], 14) == 100  # only gains
    assert ind.rsi([D(x) for x in range(20, 1, -1)], 14) == 0  # only losses
    assert ind.rsi([D(5)] * 20, 14) == 50  # no movement
    zigzag = [D(10 + (i % 2)) for i in range(40)]
    value = ind.rsi(zigzag, 14)
    assert value is not None and D(40) < value < D(60)
    assert ind.rsi([D(1), D(2)], 14) is None


def test_rsi2_is_low_after_two_down_days() -> None:
    value = ind.rsi([D(x) for x in (100, 101, 102, 103, 104, 101, 98)], 2)
    assert value is not None and value < D(10)


def test_bollinger_bands_bracket_the_mean() -> None:
    bands = ind.bollinger([D(x) for x in (10, 12, 11, 13, 12, 14)], 5, D(2))
    assert bands is not None
    low, mid, high = bands
    assert low < mid < high and mid == D("12.4")
    assert ind.bollinger([D(1)], 5, D(2)) is None


def test_highest_lowest_returns_zscore_percentile() -> None:
    assert ind.highest(px, 3) == 15 and ind.lowest(px, 3) == 13
    assert ind.highest(px, 9) is None
    assert ind.returns([D(100), D(110), D(99)]) == [D("0.1"), D("-0.1")]
    assert ind.returns([D(0), D(5)]) == []  # a zero base is skipped, not divided by
    z = ind.zscore([D(x) for x in (1, 2, 3, 4, 10)], 5)
    assert z is not None and z > 1
    assert ind.zscore([D(5)] * 5, 5) is None  # no variance
    assert ind.percentile_rank([D(x) for x in (1, 2, 3, 4, 5)], 5) == 100
    assert ind.percentile_rank([D(x) for x in (5, 4, 3, 2, 1)], 5) == 0
    assert ind.percentile_rank([D(1)], 1) is None


def test_adx_separates_a_trend_from_noise() -> None:
    trend = make_bars("X", [100 + 2 * i for i in range(60)], spread="0.3")
    noise = make_bars("X", [(100, 103, 99, 102, 98, 101)[i % 6] for i in range(60)], spread="0.3")
    t, n = ind.adx(trend, 14), ind.adx(noise, 14)
    assert t is not None and n is not None
    assert t > D(40)
    assert n < D(25)
    assert ind.adx(trend[:20], 14) is None
