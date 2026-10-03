"""Trend following: Donchian channel breakout with an ATR trailing stop.

Buy when the close breaks above the highest high of the previous ``entry_n`` bars, optionally only
when ADX shows a trend.  Exit when the close falls below the lowest low of the previous ``exit_n``
bars.  The protective stop starts ``atr_mult`` ATRs below the entry and trails the close upward
(never down).  Shorts are available when the instrument allows them and ``allow_short`` is 1.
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
from bot.strategies.common import bounded_stop_distance
from bot.strategies.indicators import adx, atr, donchian

__all__ = ["TrendFollowing"]

D = Decimal


class TrendFollowing(Strategy):
    id = "trend_following"
    version = "1.0"

    @classmethod
    def parameters(cls) -> ParamSpace:
        return {
            "entry_n": ParamDef(D(55), D(20), D(100), D(5), "breakout lookback (bars)"),
            "exit_n": ParamDef(D(20), D(10), D(50), D(5), "exit channel lookback (bars)"),
            "atr_mult": ParamDef(D(3), D(2), D(4), D("0.5"), "stop distance in ATRs"),
            "min_stop_pct": ParamDef(D("3.5"), D(1), D(8), D("0.5"), "stop floor, % of price"),
            "adx_min": ParamDef(D(0), D(0), D(30), D(5), "minimum ADX to enter (0 = off)"),
            "allow_short": ParamDef(D(0), D(0), D(1), D(1), "1 to also trade the short side"),
        }

    @classmethod
    def requirements(cls) -> Requirements:
        return Requirements(frozenset(), frozenset({Timeframe.D1}), min_history_bars=130)

    def _need(self) -> int:
        return max(self.pi("entry_n"), self.pi("exit_n"), 29) + 2

    def on_bar(self, ctx: StrategyContext, instrument_key: str) -> Sequence[StrategyAction]:
        bars = ctx.bars(instrument_key, self._need() + 1)
        if len(bars) < self._need():
            return ()
        last, prior = bars[-1], bars[:-1]
        held = ctx.position(instrument_key)
        entry_ch = donchian(prior, self.pi("entry_n"))
        exit_ch = donchian(prior, self.pi("exit_n"))
        if entry_ch is None or exit_ch is None:
            return ()
        if held > 0 and last.close < exit_ch[0]:
            return [ExitSignal(instrument_key, "closed below exit channel", self.id)]
        if held < 0 and last.close > exit_ch[1]:
            return [ExitSignal(instrument_key, "closed above exit channel", self.id)]
        if held != 0:
            return ()
        if self.pi("adx_min") > 0:
            strength = adx(bars, 14)
            if strength is None or strength < self.p("adx_min"):
                return ()
        side = None
        if last.close > entry_ch[1]:
            side = Side.BUY
        elif (
            last.close < entry_ch[0]
            and self.pi("allow_short")
            and ctx.spec(instrument_key).allows_short
        ):
            side = Side.SELL
        if side is None:
            return ()
        vol = atr(bars, 14)
        if vol is None:
            return ()
        dist = bounded_stop_distance(last.close, vol, self.p("atr_mult"), self.p("min_stop_pct"))
        if dist is None:
            return ()
        stop = last.close - dist if side is Side.BUY else last.close + dist
        return [self.make_signal(ctx, instrument_key, side, stop, reason=f"donchian {side.value}")]

    def update_stop(self, ctx: StrategyContext, instrument_key: str) -> Decimal | None:
        held, current = ctx.position(instrument_key), ctx.open_stop(instrument_key)
        bars = ctx.bars(instrument_key, 30)
        vol = atr(bars, 14)
        if held == 0 or current is None or vol is None:
            return None
        dist = bounded_stop_distance(
            bars[-1].close, vol, self.p("atr_mult"), self.p("min_stop_pct")
        )
        if dist is None:
            return None
        return bars[-1].close - dist if held > 0 else bars[-1].close + dist
