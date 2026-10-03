"""Exact (``Decimal``) technical indicators over lists of completed bars/prices.

Every function takes the *trailing* window it needs and returns ``None`` when there is not enough
history, so a strategy can never act on a half-formed indicator.  Nothing here looks past the last
element, so passing only completed bars (as ``StrategyContext`` does) is look-ahead-safe.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal, localcontext
from itertools import pairwise

from bot.core.market import Bar

__all__ = [
    "adx",
    "atr",
    "bollinger",
    "donchian",
    "ema",
    "highest",
    "lowest",
    "percentile_rank",
    "returns",
    "rsi",
    "sma",
    "stdev",
    "true_ranges",
    "zscore",
]

_ZERO = Decimal(0)
_HUNDRED = Decimal(100)


def sma(values: Sequence[Decimal], n: int) -> Decimal | None:
    if n < 1 or len(values) < n:
        return None
    return sum(values[-n:], _ZERO) / n


def ema(values: Sequence[Decimal], n: int) -> Decimal | None:
    """Exponential moving average seeded with the SMA of the first ``n`` values."""
    if n < 1 or len(values) < n:
        return None
    alpha = Decimal(2) / (n + 1)
    value = sum(values[:n], _ZERO) / n
    for x in values[n:]:
        value = alpha * x + (1 - alpha) * value
    return value


def stdev(values: Sequence[Decimal], n: int) -> Decimal | None:
    """Sample standard deviation of the last ``n`` values."""
    if n < 2 or len(values) < n:
        return None
    window = values[-n:]
    mean = sum(window, _ZERO) / n
    variance = sum(((x - mean) ** 2 for x in window), _ZERO) / (n - 1)
    with localcontext() as ctx:
        ctx.prec = 40
        return variance.sqrt()


def true_ranges(bars: Sequence[Bar]) -> list[Decimal]:
    out: list[Decimal] = []
    for i, bar in enumerate(bars):
        if i == 0:
            out.append(bar.high - bar.low)
            continue
        prev = bars[i - 1].close
        out.append(max(bar.high - bar.low, abs(bar.high - prev), abs(bar.low - prev)))
    return out


def atr(bars: Sequence[Bar], n: int) -> Decimal | None:
    """Wilder's average true range."""
    if n < 1 or len(bars) < n + 1:
        return None
    trs = true_ranges(bars)[1:]
    value = sum(trs[:n], _ZERO) / n
    for tr in trs[n:]:
        value = (value * (n - 1) + tr) / n
    return value


def rsi(closes: Sequence[Decimal], n: int) -> Decimal | None:
    """Wilder's RSI (0-100)."""
    if n < 1 or len(closes) < n + 1:
        return None
    changes = [b - a for a, b in pairwise(closes)]
    gain = sum((c for c in changes[:n] if c > 0), _ZERO) / n
    loss = sum((-c for c in changes[:n] if c < 0), _ZERO) / n
    for c in changes[n:]:
        gain = (gain * (n - 1) + (c if c > 0 else _ZERO)) / n
        loss = (loss * (n - 1) + (-c if c < 0 else _ZERO)) / n
    if loss == 0:
        return _HUNDRED if gain > 0 else Decimal(50)
    return _HUNDRED - _HUNDRED / (1 + gain / loss)


def bollinger(
    closes: Sequence[Decimal], n: int, k: Decimal
) -> tuple[Decimal, Decimal, Decimal] | None:
    """``(lower, middle, upper)`` bands: SMA(n) +/- k standard deviations."""
    mid, sd = sma(closes, n), stdev(closes, n)
    if mid is None or sd is None:
        return None
    return mid - k * sd, mid, mid + k * sd


def highest(values: Sequence[Decimal], n: int) -> Decimal | None:
    return max(values[-n:]) if n >= 1 and len(values) >= n else None


def lowest(values: Sequence[Decimal], n: int) -> Decimal | None:
    return min(values[-n:]) if n >= 1 and len(values) >= n else None


def donchian(bars: Sequence[Bar], n: int) -> tuple[Decimal, Decimal] | None:
    """``(lowest low, highest high)`` of the last ``n`` bars."""
    if len(bars) < n or n < 1:
        return None
    window = bars[-n:]
    return min(b.low for b in window), max(b.high for b in window)


def returns(closes: Sequence[Decimal]) -> list[Decimal]:
    return [b / a - 1 for a, b in pairwise(closes) if a != 0]


def zscore(values: Sequence[Decimal], n: int) -> Decimal | None:
    """How many standard deviations the last value is from the mean of the last ``n``."""
    mean, sd = sma(values, n), stdev(values, n)
    if mean is None or sd is None or sd == 0:
        return None
    return (values[-1] - mean) / sd


def percentile_rank(values: Sequence[Decimal], n: int) -> Decimal | None:
    """Rank (0-100) of the last value among the last ``n`` values."""
    if n < 2 or len(values) < n:
        return None
    window = values[-n:]
    below = sum(1 for x in window[:-1] if x < window[-1])
    return Decimal(below) / (n - 1) * _HUNDRED


def adx(bars: Sequence[Bar], n: int) -> Decimal | None:
    """Wilder's ADX (trend strength 0-100)."""
    if n < 2 or len(bars) < 2 * n + 1:
        return None
    plus_dm: list[Decimal] = []
    minus_dm: list[Decimal] = []
    for prev, cur in pairwise(bars):
        up, down = cur.high - prev.high, prev.low - cur.low
        plus_dm.append(up if up > down and up > 0 else _ZERO)
        minus_dm.append(down if down > up and down > 0 else _ZERO)
    trs = true_ranges(bars)[1:]

    def smooth(series: list[Decimal]) -> list[Decimal]:
        value = sum(series[:n], _ZERO)
        out = [value]
        for x in series[n:]:
            value = value - value / n + x
            out.append(value)
        return out

    s_tr, s_plus, s_minus = smooth(trs), smooth(plus_dm), smooth(minus_dm)
    dx: list[Decimal] = []
    for tr, p, m in zip(s_tr, s_plus, s_minus, strict=True):
        if tr == 0:
            dx.append(_ZERO)
            continue
        pdi, mdi = _HUNDRED * p / tr, _HUNDRED * m / tr
        dx.append(_ZERO if pdi + mdi == 0 else _HUNDRED * abs(pdi - mdi) / (pdi + mdi))
    if len(dx) < n:
        return None
    value = sum(dx[:n], _ZERO) / n
    for x in dx[n:]:
        value = (value * (n - 1) + x) / n
    return value
