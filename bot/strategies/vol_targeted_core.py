"""Volatility-aware index core: stay invested while the trend and volatility regime allow it.

Intended for a broad index ETF.  Hold a long position while the close is above its ``trend_n``-bar
average **and** realised volatility is below ``vol_cap`` (annualised, in percent); step aside
otherwise.  The position *size* is not set here: the Risk Engine sizes from the stop and scales
down when volatility is elevated, so this strategy only decides when to be in.  The stop is wide
(``atr_mult`` ATRs) because the exit is the regime filter, not the stop.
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
from bot.strategies.indicators import atr, returns, sma, stdev

__all__ = ["VolTargetedCore"]

D = Decimal


class VolTargetedCore(Strategy):
    id = "vol_targeted_core"
    version = "1.0"

    @classmethod
    def parameters(cls) -> ParamSpace:
        return {
            "trend_n": ParamDef(D(200), D(100), D(250), D(50), "trend filter length"),
            "vol_n": ParamDef(D(20), D(10), D(60), D(10), "realised volatility window"),
            "vol_cap": ParamDef(
                D(30), D(15), D(50), D(5), "step aside above this annualised vol %"
            ),
            "buffer_pct": ParamDef(
                D("1.0"), D(0), D(3), D("0.5"), "band around the average to avoid whipsaw"
            ),
            "atr_mult": ParamDef(D(4), D(2), D("4.5"), D("0.5"), "disaster stop in ATRs"),
            "min_stop_pct": ParamDef(D("3.5"), D(1), D(8), D("0.5"), "stop floor, % of price"),
        }

    @classmethod
    def requirements(cls) -> Requirements:
        return Requirements(frozenset(), frozenset({Timeframe.D1}), min_history_bars=210)

    def _annual_vol(self, px: list[Decimal]) -> Decimal | None:
        sd = stdev(returns(px), self.pi("vol_n"))
        return sd * D(252).sqrt() * 100 if sd is not None else None

    def on_bar(self, ctx: StrategyContext, instrument_key: str) -> Sequence[StrategyAction]:
        bars = ctx.bars(instrument_key, self.pi("trend_n") + 30)
        if len(bars) < self.pi("trend_n"):
            return ()
        px = closes(bars)
        trend, vol = sma(px, self.pi("trend_n")), self._annual_vol(px)
        if trend is None or vol is None:
            return ()
        buffer = trend * self.p("buffer_pct") / 100
        held = ctx.position(instrument_key)
        if held > 0:
            if px[-1] < trend - buffer or vol > self.p("vol_cap"):
                return [ExitSignal(instrument_key, "regime filter off", self.id)]
            return ()
        if held < 0 or px[-1] <= trend + buffer or vol > self.p("vol_cap"):
            return ()
        atr_now = atr(bars, 14)
        if atr_now is None:
            return ()
        dist = bounded_stop_distance(px[-1], atr_now, self.p("atr_mult"), self.p("min_stop_pct"))
        if dist is None:
            return ()
        return [
            self.make_signal(
                ctx, instrument_key, Side.BUY, px[-1] - dist, reason="trend on, vol ok"
            )
        ]
