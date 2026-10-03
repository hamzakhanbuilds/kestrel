"""Opening-range breakout (intraday).

The opening range is the high/low of the first ``range_bars`` bars of the session.  After it forms,
buy a close above the range high (sell a close below the low if shorts are allowed and enabled).
The stop is the opposite side of the range, widened to ``min_stop_pct`` of price when the range is
narrower (the Risk Engine refuses stops so tight that the position would exceed the per-instrument
cap) and skipped when that floor is wider than 4.8 x ATR (the engine would refuse it).  Under the
Balanced profile (0.5 % risk, 15 % cap) the floor is about 3.4 % of price, far wider than a normal
intraday ATR, so this strategy ships **disabled** and is meant for volatile instruments or a limits
profile that allows it.  Positions are closed ``flatten_after`` bars into the session; at most
one trade per day.

A "session" here is one UTC calendar day, correct for every supported cash-equity venue; 24-hour
markets (crypto, forex) need a session definition that this version does not provide.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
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
from bot.strategies.common import bounded_stop_distance, same_session
from bot.strategies.indicators import atr

__all__ = ["OpeningRangeBreakout"]

D = Decimal


class OpeningRangeBreakout(Strategy):
    id = "opening_range_breakout"
    version = "1.0"

    def __init__(self, params: dict[str, Decimal] | None = None) -> None:
        super().__init__(params)
        self._traded_on: dict[str, date] = {}  # instrument -> date of its trade

    @classmethod
    def parameters(cls) -> ParamSpace:
        return {
            "range_bars": ParamDef(D(2), D(1), D(8), D(1), "bars that form the opening range"),
            "flatten_after": ParamDef(
                D(22), D(8), D(26), D(2), "close the trade this many bars into the session"
            ),
            "min_stop_pct": ParamDef(D("2.5"), D("0.5"), D(6), D("0.5"), "stop floor, % of price"),
            "allow_short": ParamDef(D(0), D(0), D(1), D(1), "1 to also trade the short side"),
        }

    @classmethod
    def requirements(cls) -> Requirements:
        return Requirements(
            frozenset(),
            frozenset({Timeframe.M5, Timeframe.M15, Timeframe.M30}),
            min_history_bars=40,
        )

    def on_bar(self, ctx: StrategyContext, instrument_key: str) -> Sequence[StrategyAction]:
        history = ctx.bars(instrument_key, 120)
        if not history:
            return ()
        last = history[-1]
        today = [b for b in history if same_session(b, last)]
        n_range = self.pi("range_bars")
        held = ctx.position(instrument_key)
        if held != 0:
            new_session = len(today) == 1 and len(history) > 1  # still holding from yesterday
            if len(today) >= self.pi("flatten_after") or new_session:
                return [ExitSignal(instrument_key, "end-of-day flatten", self.id)]
            return ()
        if len(today) <= n_range or self._traded_on.get(instrument_key) == last.exchange_ts.date():
            return ()
        if len(today) >= self.pi("flatten_after") - 1:
            return ()  # too late in the session to open a trade
        opening = today[:n_range]
        high, low = max(b.high for b in opening), min(b.low for b in opening)
        vol = atr(history, 14)
        if vol is None:
            return ()
        if last.close > high:
            side, natural = Side.BUY, last.close - low
        elif last.close < low and self.pi("allow_short") and ctx.spec(instrument_key).allows_short:
            side, natural = Side.SELL, high - last.close
        else:
            return ()
        # Range-based stop, widened to the floor the Risk Engine's position cap needs; skipped when
        # that is wider than the engine's ATR sanity limit (the instrument is too quiet intraday).
        dist = bounded_stop_distance(last.close, vol, natural / vol, self.p("min_stop_pct"))
        if dist is None:
            return ()
        stop = last.close - dist if side is Side.BUY else last.close + dist
        self._traded_on[instrument_key] = last.exchange_ts.date()
        return [
            self.make_signal(ctx, instrument_key, side, stop, reason=f"opening range {side.value}")
        ]
