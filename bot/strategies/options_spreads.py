"""Defined-risk options spreads (bull put / bear call credit spreads).  **Off by default.**

Status: *planned, not executable.*  A credit spread is two option legs that must be sent and
managed together, and the platform does not yet have (a) an option-chain data model or (b) a
multi-leg order type in the OMS.  Until both exist this strategy refuses to run enabled: it raises
rather than emit a single leg, because a lone short option is **not** defined-risk and the whole
point of the strategy is that the maximum loss is known when the trade is opened.

What is implemented now is the selection logic as a pure function (``plan_credit_spread``), tested
on its own, so the strategy can be completed once the chain and multi-leg pieces land:

* choose the short strike at a target distance from spot (a proxy for delta using implied
  volatility and days to expiry);
* choose the long strike ``width`` points beyond it;
* maximum loss = width - credit, maximum gain = credit; refuse the trade when the credit is below
  ``min_credit_ratio`` of the width, or the maximum loss exceeds the per-trade risk budget.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from bot.core.enums import Timeframe
from bot.strategies.base import (
    ParamDef,
    ParamSpace,
    Requirements,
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


class OptionsSpreads(Strategy):
    id = "options_spreads"
    version = "0.1"

    @classmethod
    def parameters(cls) -> ParamSpace:
        return {
            "enabled": ParamDef(D(0), D(0), D(1), D(1), "must stay 0 until multi-leg orders exist"),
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
        if self.pi("enabled"):
            raise NotImplementedError(
                "options_spreads cannot run enabled: the platform has no option-chain model or "
                "multi-leg order type yet, and a single short option is not defined-risk"
            )
        return ()
