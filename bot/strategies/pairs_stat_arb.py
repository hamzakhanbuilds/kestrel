"""Statistical arbitrage on pairs: trade the spread between two related instruments.

For each configured pair (A, B) estimate the hedge ratio beta by least squares on log prices over
``lookback`` bars, form the spread ``ln A - beta ln B`` and its z-score.  When the z-score exceeds
``entry_z`` the pair is stretched: sell the rich leg and buy the cheap one.  Close both when the
z-score is back inside ``exit_z`` or the spread stretches to ``stop_z`` (the relationship may have
broken).  Each leg also carries an ATR disaster stop.

Both legs must be tradable: if the short leg cannot be sold short the pair is skipped.  Position
sizes come from the Risk Engine per leg, so dollar-neutrality is approximate.  Pairs are supplied
by the caller (``pairs=[("XNAS:A", "XNAS:B")]``); choosing them by in-sample correlation alone is
the classic way to fool yourself, so the walk-forward report re-tests the relationship out of
sample.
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
from bot.strategies.indicators import atr

__all__ = ["PairsStatArb"]

D = Decimal


def _ols(x: Sequence[Decimal], y: Sequence[Decimal]) -> tuple[Decimal, Decimal] | None:
    """Least-squares ``y = a + b x``; ``None`` when x is constant."""
    n = Decimal(len(x))
    mx, my = sum(x, D(0)) / n, sum(y, D(0)) / n
    var = sum(((v - mx) ** 2 for v in x), D(0))
    if var == 0:
        return None
    beta = sum(((a - mx) * (b - my) for a, b in zip(x, y, strict=True)), D(0)) / var
    return my - beta * mx, beta


class PairsStatArb(Strategy):
    id = "pairs_stat_arb"
    version = "1.0"

    def __init__(
        self,
        params: dict[str, Decimal] | None = None,
        *,
        pairs: Sequence[tuple[str, str]] = (),
    ) -> None:
        super().__init__(params)
        self.pairs = tuple(pairs)

    @classmethod
    def parameters(cls) -> ParamSpace:
        return {
            "lookback": ParamDef(D(120), D(60), D(250), D(10), "bars for hedge ratio and z-score"),
            "entry_z": ParamDef(D(2), D("1.5"), D(3), D("0.25"), "enter beyond this z-score"),
            "exit_z": ParamDef(D("0.5"), D(0), D(1), D("0.25"), "exit inside this z-score"),
            "stop_z": ParamDef(D(4), D(3), D(5), D("0.5"), "give up beyond this z-score"),
            "atr_mult": ParamDef(D(3), D(2), D(4), D("0.5"), "disaster stop in ATRs"),
            "min_stop_pct": ParamDef(D("3.5"), D(1), D(8), D("0.5"), "stop floor, % of price"),
        }

    @classmethod
    def requirements(cls) -> Requirements:
        return Requirements(frozenset(), frozenset({Timeframe.D1}), min_history_bars=130)

    def _zscore(self, ctx: StrategyContext, a: str, b: str) -> Decimal | None:
        n = self.pi("lookback")
        bars_a, bars_b = ctx.bars(a, n), ctx.bars(b, n)
        if len(bars_a) < n or len(bars_b) < n or bars_a[-1].end_ts != bars_b[-1].end_ts:
            return None
        la, lb = [x.close.ln() for x in bars_a], [x.close.ln() for x in bars_b]
        fit = _ols(lb, la)
        if fit is None:
            return None
        alpha, beta = fit
        spread = [p - alpha - beta * q for p, q in zip(la, lb, strict=True)]
        mean = sum(spread, D(0)) / n
        sd = (sum(((s - mean) ** 2 for s in spread), D(0)) / (n - 1)).sqrt()
        return (spread[-1] - mean) / sd if sd > 0 else None

    def _leg(self, ctx: StrategyContext, key: str, side: Side, why: str) -> StrategyAction | None:
        bars = ctx.bars(key, 30)
        vol = atr(bars, 14)
        if vol is None:
            return None
        dist = bounded_stop_distance(
            bars[-1].close, vol, self.p("atr_mult"), self.p("min_stop_pct")
        )
        if dist is None:
            return None
        stop = bars[-1].close - dist if side is Side.BUY else bars[-1].close + dist
        return self.make_signal(ctx, key, side, stop, reason=why)

    def on_bar(self, ctx: StrategyContext, instrument_key: str) -> Sequence[StrategyAction]:
        actions: list[StrategyAction] = []
        for a, b in self.pairs:
            if instrument_key != a:
                continue  # act once per pair, when the first leg's bar completes
            z = self._zscore(ctx, a, b)
            if z is None:
                continue
            held_a, held_b = ctx.position(a), ctx.position(b)
            if held_a != 0 or held_b != 0:
                if abs(z) <= self.p("exit_z") or abs(z) >= self.p("stop_z"):
                    why = "spread converged" if abs(z) <= self.p("exit_z") else "spread broke out"
                    actions += [
                        ExitSignal(k, why, self.id) for k, h in ((a, held_a), (b, held_b)) if h != 0
                    ]
                continue
            if abs(z) < self.p("entry_z") or abs(z) >= self.p("stop_z"):
                continue
            rich, cheap = (a, b) if z > 0 else (b, a)
            if not ctx.spec(rich).allows_short:
                continue
            legs = [
                self._leg(ctx, rich, Side.SELL, f"pair {a}/{b} z={z:.2f}: rich leg"),
                self._leg(ctx, cheap, Side.BUY, f"pair {a}/{b} z={z:.2f}: cheap leg"),
            ]
            if all(legs):  # both legs or neither: never a lopsided half-pair
                actions += [leg for leg in legs if leg is not None]
        return actions
