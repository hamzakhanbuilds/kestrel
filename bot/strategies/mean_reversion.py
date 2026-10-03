"""Mean reversion: buy short-term weakness inside a long-term uptrend.

Mode 0 (default) is RSI(2): buy when the short RSI drops below ``entry_rsi`` while the close is
above its ``trend_n``-bar average; exit when RSI recovers above ``exit_rsi`` or after ``time_stop``
bars.  Mode 1 buys a close below the lower Bollinger band under the same trend filter and exits at
the middle band.  Long only.  The stop is wide on purpose (mean reversion needs room): it is a
disaster stop, not the exit.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal

from bot.core.enums import Side, Timeframe
from bot.core.market import Bar
from bot.strategies.base import (
    ExitSignal,
    ParamDef,
    ParamSpace,
    Requirements,
    Strategy,
    StrategyAction,
    StrategyContext,
)
from bot.strategies.common import bars_since, bounded_stop_distance, closes
from bot.strategies.indicators import atr, bollinger, rsi, sma

__all__ = ["MeanReversion"]

D = Decimal


class MeanReversion(Strategy):
    id = "mean_reversion"
    version = "1.0"

    def __init__(self, params: dict[str, Decimal] | None = None) -> None:
        super().__init__(params)
        # instrument -> end of the bar on which we first saw the position held
        self._seen_held: dict[str, datetime] = {}

    @classmethod
    def parameters(cls) -> ParamSpace:
        return {
            "mode": ParamDef(D(0), D(0), D(1), D(1), "0 = RSI, 1 = Bollinger"),
            "rsi_n": ParamDef(D(2), D(2), D(5), D(1), "RSI length"),
            "entry_rsi": ParamDef(D(10), D(5), D(25), D(5), "buy below this RSI"),
            "exit_rsi": ParamDef(D(65), D(50), D(80), D(5), "sell above this RSI"),
            "bb_n": ParamDef(D(20), D(10), D(40), D(5), "Bollinger length"),
            "bb_k": ParamDef(D(2), D(1), D(3), D("0.5"), "Bollinger width (std devs)"),
            "trend_n": ParamDef(D(200), D(100), D(250), D(50), "trend filter length"),
            "time_stop": ParamDef(D(8), D(3), D(15), D(1), "exit after this many bars"),
            "atr_mult": ParamDef(D(3), D(2), D(4), D("0.5"), "disaster stop in ATRs"),
            "min_stop_pct": ParamDef(D("3.5"), D(1), D(8), D("0.5"), "stop floor, % of price"),
        }

    @classmethod
    def requirements(cls) -> Requirements:
        return Requirements(frozenset(), frozenset({Timeframe.D1}), min_history_bars=210)

    def on_bar(self, ctx: StrategyContext, instrument_key: str) -> Sequence[StrategyAction]:
        bars = ctx.bars(instrument_key, self.pi("trend_n") + 5)
        if len(bars) < self.pi("trend_n"):
            return ()
        px = closes(bars)
        trend = sma(px, self.pi("trend_n"))
        if trend is None:
            return ()
        held = ctx.position(instrument_key)
        if held > 0:
            return self._manage(instrument_key, px, bars)
        self._seen_held.pop(instrument_key, None)
        if px[-1] <= trend or held < 0:
            return ()
        if not self._oversold(px):
            return ()
        vol = atr(bars, 14)
        if vol is None:
            return ()
        dist = bounded_stop_distance(px[-1], vol, self.p("atr_mult"), self.p("min_stop_pct"))
        if dist is None:
            return ()
        return [self.make_signal(ctx, instrument_key, Side.BUY, px[-1] - dist, reason="oversold")]

    def _oversold(self, px: list[Decimal]) -> bool:
        if self.pi("mode") == 0:
            value = rsi(px, self.pi("rsi_n"))
            return value is not None and value < self.p("entry_rsi")
        bands = bollinger(px, self.pi("bb_n"), self.p("bb_k"))
        return bands is not None and px[-1] < bands[0]

    def _manage(self, key: str, px: list[Decimal], bars: Sequence[Bar]) -> Sequence[StrategyAction]:
        first = self._seen_held.setdefault(key, bars[-1].end_ts)
        if bars_since(bars, first) >= self.pi("time_stop"):
            return [ExitSignal(key, "time stop", self.id)]
        if self.pi("mode") == 0:
            value = rsi(px, self.pi("rsi_n"))
            if value is not None and value > self.p("exit_rsi"):
                return [ExitSignal(key, "rsi recovered", self.id)]
        else:
            bands = bollinger(px, self.pi("bb_n"), self.p("bb_k"))
            if bands is not None and px[-1] >= bands[1]:
                return [ExitSignal(key, "back at the mean", self.id)]
        return ()
