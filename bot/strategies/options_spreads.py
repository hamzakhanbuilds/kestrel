"""Defined-risk options spreads (bull put / bear call credit spreads).  **Off by default; opt-in; live only.**

Status: *executable, opt-in.*  A credit spread is two option legs; the order system opens them as a pair
(``bot.oms.spreads.SpreadManager``: long leg first, the short leg only after the long has filled, closed short leg first) and
the Risk Engine approves both legs in one decision, sizing by the spread's maximum loss.  This strategy only *chooses* the
spread, from a live option chain, and emits a ``SpreadSignal``; it never emits a single option leg.

* **Direction:** bullish (bull put spread) when the last close is above its 50-bar average, otherwise bearish (bear call).
* **Strikes:** the short strike sits ``short_distance_sd`` expected moves from spot (``spot x implied vol x sqrt(days/365)``),
  the long strike ``width`` beyond it, both from strikes that have a two-sided market.
* **Price:** the credit is the *worst case* - the short leg's bid minus the long leg's ask - so a spread that only works at
  the mid is not taken.  The trade is refused below ``min_credit_ratio`` of the width.
* **Needs:** a broker that lists option contracts (Alpaca today), `enabled: 1` in the strategy parameters, the Aggressive risk
  profile (the Risk Engine refuses options below it), and live data.  **It cannot be backtested** (the backtester has no option
  data), so it is never offered by the setup wizard and is not a candidate for the learning loop's optimiser.

``plan_credit_spread`` is the pure strike-selection function, tested on its own.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from bot.core.enums import OptionType, Timeframe
from bot.core.options import OptionChain
from bot.strategies.base import (
    OptionContext,
    ParamDef,
    ParamSpace,
    Requirements,
    SpreadSignal,
    Strategy,
    StrategyAction,
    StrategyContext,
)

__all__ = ["CreditSpreadPlan", "OptionsSpreads", "plan_credit_spread"]

D = Decimal


@dataclass(frozen=True)
class CreditSpreadPlan:
    bullish: bool  # True: bull put spread; False: bear call spread
    short_strike: Decimal
    long_strike: Decimal
    width: Decimal
    credit: Decimal  # per share, as supplied by the caller's quotes
    max_loss: Decimal  # per share: width - credit
    max_gain: Decimal  # per share: credit

    @property
    def credit_ratio(self) -> Decimal:
        return self.credit / self.width


def plan_credit_spread(
    *,
    spot: Decimal,
    implied_vol: Decimal,
    days_to_expiry: int,
    strikes: Sequence[Decimal],
    bullish: bool,
    short_distance_sd: Decimal,
    width: Decimal,
    credit_for: dict[tuple[Decimal, Decimal], Decimal],
    min_credit_ratio: Decimal,
    max_loss_per_share: Decimal,
) -> CreditSpreadPlan | None:
    """Pick strikes and validate economics; ``None`` when no acceptable spread exists.

    ``credit_for`` maps ``(short_strike, long_strike)`` to the net credit per share (from live
    quotes; never estimated here).  Distances use ``spot x iv x sqrt(days/365)`` as one standard
    deviation of the expected move.
    """
    if spot <= 0 or implied_vol <= 0 or days_to_expiry <= 0 or width <= 0:
        return None
    one_sd = spot * implied_vol * (D(days_to_expiry) / D(365)).sqrt()
    target = spot - short_distance_sd * one_sd if bullish else spot + short_distance_sd * one_sd
    candidates = [k for k in strikes if (k <= target if bullish else k >= target)]
    if not candidates:
        return None
    short = max(candidates) if bullish else min(candidates)
    long = short - width if bullish else short + width
    credit = credit_for.get((short, long))
    if credit is None or long not in strikes:
        return None
    plan = CreditSpreadPlan(bullish, short, long, width, credit, width - credit, credit)
    if plan.credit_ratio < min_credit_ratio or plan.max_loss > max_loss_per_share:
        return None
    return plan


@dataclass(frozen=True)
class _View:
    spot: Decimal
    iv: Decimal
    days: int
    bullish: bool


class OptionsSpreads(Strategy):
    id = "options_spreads"
    version = "1.0"
    uses_option_chain = (
        True  # the runner loads a chain for this strategy's underlyings before each bar
    )

    @classmethod
    def parameters(cls) -> ParamSpace:
        return {
            "enabled": ParamDef(
                D(0),
                D(0),
                D(1),
                D(1),
                "0 = off (default); 1 = the customer opts in to option spreads",
            ),
            "short_distance_sd": ParamDef(
                D("1.0"), D("0.5"), D(2), D("0.25"), "short strike distance, in expected-move SDs"
            ),
            "width_pct": ParamDef(D(2), D(1), D(5), D(1), "spread width, % of spot"),
            "min_credit_ratio": ParamDef(
                D("0.25"), D("0.15"), D("0.5"), D("0.05"), "credit / width floor"
            ),
            "days_to_expiry": ParamDef(D(35), D(21), D(60), D(7), "target days to expiry"),
        }

    @classmethod
    def requirements(cls) -> Requirements:
        return Requirements(frozenset(), frozenset({Timeframe.D1}), min_history_bars=60)

    def on_bar(self, ctx: StrategyContext, instrument_key: str) -> Sequence[StrategyAction]:
        if not self.pi("enabled") or not isinstance(ctx, OptionContext):
            return ()  # off, or a context without option chains (a backtest): never a guess
        if ctx.has_spread(instrument_key):
            return ()  # one spread per underlying
        bars = ctx.bars(instrument_key, 50)
        if len(bars) < 50:
            return ()
        chain = ctx.option_chain(instrument_key)
        if chain is None:
            return ()
        spot = bars[-1].close
        bullish = spot > sum((b.close for b in bars), D(0)) / len(bars)
        kind = OptionType.PUT if bullish else OptionType.CALL
        expiry = self._expiry(chain, ctx.now.date())
        if expiry is None:
            return ()
        strikes = chain.strikes(expiry, kind)
        iv = chain.at_the_money_vol(expiry, kind, spot)
        days = (expiry - ctx.now.date()).days
        if iv is None or len(strikes) < 2 or days <= 0:
            return ()
        plan = self._best_plan(chain, expiry, kind, strikes, _View(spot, iv, days, bullish))
        if plan is None:
            return ()
        short_q = chain.get(expiry, kind, plan.short_strike)
        long_q = chain.get(expiry, kind, plan.long_strike)
        if short_q is None or long_q is None:
            return ()
        return (
            SpreadSignal(
                underlying_key=instrument_key,
                long_leg=long_q,
                short_leg=short_q,
                bullish=bullish,
                width=plan.width,
                strategy_id=self.id,
                strategy_version=self.version,
                reason=(
                    f"{'bull put' if bullish else 'bear call'} spread {plan.short_strike}/"
                    f"{plan.long_strike} exp {expiry}: credit {plan.credit}, max loss {plan.max_loss}"
                ),
                created_at=ctx.now,
            ),
        )

    def _expiry(self, chain: OptionChain, today: date) -> date | None:
        target = self.pi("days_to_expiry")
        listed = [e for e in chain.expiries() if (e - today).days > 0]
        return min(listed, key=lambda e: abs((e - today).days - target)) if listed else None

    def _best_plan(
        self,
        chain: OptionChain,
        expiry: date,
        kind: OptionType,
        strikes: list[Decimal],
        view: _View,
    ) -> CreditSpreadPlan | None:
        """The width nearest ``width_pct`` of spot that the chain actually lists, priced worst-case."""
        spot, bullish = view.spot, view.bullish
        target = spot * self.p("width_pct") / 100
        widths = sorted(
            {abs(a - b) for a in strikes for b in strikes if a != b}, key=lambda w: abs(w - target)
        )
        for width in widths[:3]:
            credit_for: dict[tuple[Decimal, Decimal], Decimal] = {}
            for short in strikes:
                long = short - width if bullish else short + width
                s_q, l_q = chain.get(expiry, kind, short), chain.get(expiry, kind, long)
                if s_q and l_q and s_q.bid is not None and l_q.ask is not None:
                    credit_for[(short, long)] = (
                        s_q.bid - l_q.ask
                    )  # worst case: sell at bid, buy at ask
            plan = plan_credit_spread(
                spot=spot,
                implied_vol=view.iv,
                days_to_expiry=view.days,
                strikes=strikes,
                bullish=bullish,
                short_distance_sd=self.p("short_distance_sd"),
                width=width,
                credit_for=credit_for,
                min_credit_ratio=self.p("min_credit_ratio"),
                max_loss_per_share=width,
            )
            if plan is not None and plan.credit > 0:
                return plan
        return None
