"""Correlations of instruments' returns from the bars the running bot already keeps (SPEC §8.3 check 13, §6).

The Risk Engine's correlation check needs ``correlation(a, b)``.  Without it the engine assumes that every pair is correlated,
which is safe but caps the whole book at one cluster's limit.  This provider computes the Pearson correlation of close-to-close
returns over the most recent ``lookback`` bars both instruments share (matched by bar time), in Decimal arithmetic.  Fewer than
``min_returns`` shared returns, or a flat series, give ``None`` (unknown), and the engine then keeps assuming correlation.
"""

from __future__ import annotations

from decimal import Decimal, localcontext
from itertools import pairwise

from bot.runtime.state import BarStore

__all__ = ["BarCorrelations"]


class BarCorrelations:
    def __init__(self, bars: BarStore, *, lookback: int = 60, min_returns: int = 20) -> None:
        if lookback < 3 or min_returns < 2 or min_returns > lookback:
            raise ValueError("need 2 <= min_returns <= lookback and lookback >= 3")
        self.bars, self.lookback, self.min_returns = bars, lookback, min_returns
        self._cache: dict[tuple[str, str], tuple[object, Decimal | None]] = {}

    def _returns(self, key: str) -> dict[object, Decimal]:
        series = list(self.bars.get(key, self.lookback + 1))
        out: dict[object, Decimal] = {}
        for prev, bar in pairwise(series):
            if prev.close > 0:
                out[bar.exchange_ts] = bar.close / prev.close - 1
        return out

    def correlation(self, a: str, b: str) -> Decimal | None:
        if a == b:
            return Decimal(1)
        pair = (a, b) if a < b else (b, a)
        last_a, last_b = self.bars.last(a), self.bars.last(b)
        stamp = (
            last_a.exchange_ts if last_a else None,
            last_b.exchange_ts if last_b else None,
        )
        cached = self._cache.get(pair)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        value = self._compute(*pair)
        self._cache[pair] = (stamp, value)
        return value

    def _compute(self, a: str, b: str) -> Decimal | None:
        ra, rb = self._returns(a), self._returns(b)
        shared = sorted(set(ra) & set(rb), key=str)
        if len(shared) < self.min_returns:
            return None
        with localcontext() as ctx:
            ctx.prec = 28
            xs = [ra[t] for t in shared]
            ys = [rb[t] for t in shared]
            n = Decimal(len(shared))
            mx, my = sum(xs, Decimal(0)) / n, sum(ys, Decimal(0)) / n
            sxy = sum(((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)), Decimal(0))
            sxx = sum(((x - mx) ** 2 for x in xs), Decimal(0))
            syy = sum(((y - my) ** 2 for y in ys), Decimal(0))
            if sxx == 0 or syy == 0:
                return None
            rho = sxy / (sxx * syy).sqrt()
        return max(Decimal(-1), min(Decimal(1), rho)).quantize(Decimal("0.0001"))
