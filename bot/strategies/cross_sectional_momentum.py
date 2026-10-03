"""Cross-sectional momentum: hold the strongest instruments of a universe, rebalance monthly.

Rank every instrument by its return over ``lookback`` bars skipping the most recent ``skip`` bars
(the classic 12-1 month momentum on daily bars).  On each rebalance (every ``rebalance_every``
bars) buy those in the top ``top_fraction`` that also trade above their long-term average, and exit
holdings that have dropped out.  The universe is whatever the strategy is run on: results depend
heavily on it, and a universe of today's survivors flatters this strategy (see the report's
survivorship warning).
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from bot.core.enums import Side, Timeframe
from bot.strategies.base import (
    ExitSignal,
    ParamDef,
    ParamSpace,
    Requirements,
    Strategy,
    StrategyAction,
    StrategyContext,
)
from bot.strategies.common import bounded_stop_distance, closes
from bot.strategies.indicators import atr, sma

__all__ = ["CrossSectionalMomentum"]

D = Decimal


class CrossSectionalMomentum(Strategy):
    id = "cross_sectional_momentum"
    version = "1.0"

    def __init__(
        self, params: dict[str, Decimal] | None = None, *, universe: Sequence[str] = ()
    ) -> None:
        super().__init__(params)
        # Fixed up front: discovering the universe as bars arrive would make a name's rank depend
        # on the order instruments happen to be processed.
        self._universe = sorted(set(universe))

    @classmethod
    def parameters(cls) -> ParamSpace:
        return {
            "lookback": ParamDef(D(252), D(120), D(252), D(21), "momentum window (bars)"),
            "skip": ParamDef(D(21), D(0), D(42), D(21), "most recent bars excluded"),
            "top_fraction": ParamDef(
                D("0.3"), D("0.1"), D("0.5"), D("0.1"), "share of universe to hold"
            ),
            "rebalance_every": ParamDef(D(21), D(5), D(63), D(1), "bars between rebalances"),
            "trend_n": ParamDef(
                D(200), D(100), D(250), D(50), "also require close above this average"
            ),
            "atr_mult": ParamDef(D(3), D(2), D(4), D("0.5"), "disaster stop in ATRs"),
            "min_stop_pct": ParamDef(D("3.5"), D(1), D(8), D("0.5"), "stop floor, % of price"),
            "min_universe": ParamDef(
                D(4), D(2), D(20), D(1), "do nothing below this many instruments"
            ),
        }

    @classmethod
    def requirements(cls) -> Requirements:
        return Requirements(frozenset(), frozenset({Timeframe.D1}), min_history_bars=275)

    def _momentum(self, ctx: StrategyContext, key: str, at: int) -> Decimal | None:
        px = closes(ctx.bars(key))
        look, skip = self.pi("lookback"), self.pi("skip")
        if len(px) < look + skip + 1 or len(px) != at:
            return None  # a peer whose bars are not aligned with this instant is not ranked
        end = len(px) - 1 - skip
        start = end - look + 1
        return px[end] / px[start] - 1 if px[start] != 0 else None

    def on_bar(self, ctx: StrategyContext, instrument_key: str) -> Sequence[StrategyAction]:
        if instrument_key not in self._universe:
            return ()
        n = len(ctx.bars(instrument_key))
        if n < self.pi("lookback") + self.pi("skip") + 1 or n % self.pi("rebalance_every") != 0:
            return ()
        scores = {k: self._momentum(ctx, k, n) for k in self._universe}
        ranked = sorted(((v, k) for k, v in scores.items() if v is not None), reverse=True)
        if len(ranked) < self.pi("min_universe"):
            return ()
        top = max(1, int(len(ranked) * self.p("top_fraction")))
        winners = {k for _, k in ranked[:top]}
        held = ctx.position(instrument_key)
        if held > 0 and instrument_key not in winners:
            return [ExitSignal(instrument_key, "dropped out of the top group", self.id)]
        if held != 0 or instrument_key not in winners:
            return ()
        bars = ctx.bars(instrument_key, self.pi("trend_n") + 2)
        trend = sma(closes(bars), self.pi("trend_n"))
        vol = atr(bars, 14)
        if trend is None or vol is None or bars[-1].close <= trend:
            return ()
        dist = bounded_stop_distance(
            bars[-1].close, vol, self.p("atr_mult"), self.p("min_stop_pct")
        )
        if dist is None:
            return ()
        return [
            self.make_signal(
                ctx, instrument_key, Side.BUY, bars[-1].close - dist, reason="top momentum"
            )
        ]
