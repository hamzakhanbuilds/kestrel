"""AI-assisted swing trading, with the AI kept on a leash.

An *advisor* looks at an instrument's completed bars and returns a direction and a confidence.
That is all it can do.  The strategy decides whether to act on it, and everything that matters for
safety is outside the advisor's reach: the stop distance is computed here from ATR, the position
size belongs to the Risk Engine, and every order still passes every Risk Engine check.  An advisor
that raises, returns nonsense or is unavailable produces **no trade** (fail closed).

The shipped ``RuleBasedAdvisor`` is deterministic and has no learned component; it exists so the
strategy is testable and useful out of the box.  A learned model plugs in by implementing the
``Advisor`` protocol, and it must earn its place the same way any strategy does: walk-forward
out-of-sample results, look-ahead check, and the promotion gates in the Learning Loop.  Nothing here
calls an external service.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol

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
from bot.strategies.indicators import atr, returns, rsi, sma, stdev

__all__ = ["Advice", "Advisor", "AiSwing", "RuleBasedAdvisor"]

D = Decimal


@dataclass(frozen=True)
class Advice:
    direction: int  # +1 long, 0 stand aside, -1 avoid / exit
    confidence: Decimal  # 0..1
    rationale: str


class Advisor(Protocol):
    def advise(self, instrument_key: str, bars: Sequence[Bar]) -> Advice: ...


class RuleBasedAdvisor:
    """Votes of four simple conditions; confidence is the share that agree (never learned)."""

    def advise(self, instrument_key: str, bars: Sequence[Bar]) -> Advice:
        px = closes(bars)
        fast, slow = sma(px, 50), sma(px, 200)
        value = rsi(px, 14)
        vol = stdev(returns(px), 20)
        if fast is None or slow is None or value is None or vol is None or len(px) < 25:
            return Advice(0, D(0), "not enough history")
        votes = {
            "uptrend (50>200)": fast > slow,
            "price above 50": px[-1] > fast,
            "momentum (20-bar return > 0)": px[-1] > px[-21],
            "pullback not extreme (RSI 40-70)": D(40) <= value <= D(70),
        }
        agree = [name for name, ok in votes.items() if ok]
        confidence = D(len(agree)) / D(len(votes))
        if fast <= slow:  # no long trades against the primary trend
            return Advice(-1, confidence, "primary trend down")
        return Advice(1 if confidence >= D("0.5") else 0, confidence, "; ".join(agree) or "none")


class AiSwing(Strategy):
    id = "ai_swing"
    version = "1.0"

    def __init__(
        self, params: dict[str, Decimal] | None = None, *, advisor: Advisor | None = None
    ) -> None:
        super().__init__(params)
        self.advisor: Advisor = advisor or RuleBasedAdvisor()
        self._seen_held: dict[str, datetime] = {}

    @classmethod
    def parameters(cls) -> ParamSpace:
        return {
            "min_confidence": ParamDef(
                D("0.75"), D("0.5"), D(1), D("0.25"), "act only at or above this"
            ),
            "max_hold": ParamDef(D(20), D(5), D(40), D(5), "exit after this many bars"),
            "atr_mult": ParamDef(D(3), D(2), D(4), D("0.5"), "stop distance in ATRs"),
            "min_stop_pct": ParamDef(D("3.5"), D(1), D(8), D("0.5"), "stop floor, % of price"),
        }

    @classmethod
    def requirements(cls) -> Requirements:
        return Requirements(frozenset(), frozenset({Timeframe.D1}), min_history_bars=210)

    def _advice(self, key: str, bars: Sequence[Bar]) -> Advice | None:
        try:
            advice = self.advisor.advise(key, bars)
        except Exception:  # a broken advisor must never become a trade
            return None
        ok = (
            advice.direction in (-1, 0, 1)
            and advice.confidence.is_finite()
            and D(0) <= advice.confidence <= D(1)
        )
        return advice if ok else None

    def on_bar(self, ctx: StrategyContext, instrument_key: str) -> Sequence[StrategyAction]:
        bars = ctx.bars(instrument_key, 260)
        if len(bars) < 210:
            return ()
        advice = self._advice(instrument_key, bars)
        held = ctx.position(instrument_key)
        if held > 0:
            first = self._seen_held.setdefault(instrument_key, bars[-1].end_ts)
            weak = advice is None or advice.direction <= 0
            if weak or bars_since(bars, first) >= self.pi("max_hold"):
                return [
                    ExitSignal(instrument_key, "advice faded" if weak else "time stop", self.id)
                ]
            return ()
        self._seen_held.pop(instrument_key, None)
        if held < 0 or advice is None or advice.direction != 1:
            return ()
        if advice.confidence < self.p("min_confidence"):
            return ()
        vol = atr(bars, 14)
        if vol is None:
            return ()
        dist = bounded_stop_distance(
            bars[-1].close, vol, self.p("atr_mult"), self.p("min_stop_pct")
        )
        if dist is None:
            return ()
        reason = f"advisor {advice.confidence:.2f}: {advice.rationale}"[:200]
        return [
            self.make_signal(ctx, instrument_key, Side.BUY, bars[-1].close - dist, reason=reason)
        ]
