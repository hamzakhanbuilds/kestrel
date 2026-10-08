"""The strategy catalogue: what exists, how to build it, and whether it may run.

``status`` is honest: ``ready`` strategies can be backtested and (after walk-forward and the paper
gate) promoted; ``opt_in`` ones execute only live, when the customer enables them in the
configuration (they cannot be backtested and the wizard never offers them); ``planned`` ones
cannot yet execute.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from bot.strategies.ai_swing import AiSwing
from bot.strategies.base import Strategy
from bot.strategies.cross_sectional_momentum import CrossSectionalMomentum
from bot.strategies.mean_reversion import MeanReversion
from bot.strategies.opening_range_breakout import OpeningRangeBreakout
from bot.strategies.options_spreads import OptionsSpreads
from bot.strategies.pairs_stat_arb import PairsStatArb
from bot.strategies.trend_following import TrendFollowing
from bot.strategies.vol_targeted_core import VolTargetedCore

__all__ = ["CATALOGUE", "StrategyInfo", "all_ids", "create", "factory", "info"]


@dataclass(frozen=True)
class StrategyInfo:
    cls: type[Strategy]
    status: str  # "ready" | "opt_in" (live only, explicit opt-in) | "planned"
    summary: str
    default_enabled: bool
    doc: str


CATALOGUE: dict[str, StrategyInfo] = {
    i.cls.id: i
    for i in (
        StrategyInfo(
            TrendFollowing,
            "ready",
            "Donchian breakout with ATR trailing stop",
            True,
            "docs/strategies/trend_following.md",
        ),
        StrategyInfo(
            MeanReversion,
            "ready",
            "RSI(2) / Bollinger dips inside an uptrend",
            True,
            "docs/strategies/mean_reversion.md",
        ),
        StrategyInfo(
            OpeningRangeBreakout,
            "ready",
            "Intraday opening-range breakout",
            False,
            "docs/strategies/opening_range_breakout.md",
        ),
        StrategyInfo(
            CrossSectionalMomentum,
            "ready",
            "Hold the top-momentum names of a universe",
            True,
            "docs/strategies/cross_sectional_momentum.md",
        ),
        StrategyInfo(
            VolTargetedCore,
            "ready",
            "Index core with trend and volatility regime filter",
            True,
            "docs/strategies/vol_targeted_core.md",
        ),
        StrategyInfo(
            PairsStatArb,
            "ready",
            "Mean-reverting spread between related instruments",
            False,
            "docs/strategies/pairs_stat_arb.md",
        ),
        StrategyInfo(
            OptionsSpreads,
            "opt_in",
            "Defined-risk credit spreads (live only, explicit opt-in, Aggressive profile)",
            False,
            "docs/strategies/options_spreads.md",
        ),
        StrategyInfo(
            AiSwing,
            "ready",
            "Advisor-driven swing trades; advisor cannot touch stops or size",
            False,
            "docs/strategies/ai_swing.md",
        ),
    )
}


def all_ids() -> list[str]:
    return sorted(CATALOGUE)


def info(strategy_id: str) -> StrategyInfo:
    try:
        return CATALOGUE[strategy_id]
    except KeyError:
        raise KeyError(f"unknown strategy {strategy_id!r}; known: {', '.join(all_ids())}") from None


def create(
    strategy_id: str, params: Mapping[str, Decimal] | None = None, **kwargs: Any
) -> Strategy:
    """Build a strategy.  A ``planned`` strategy is refused so it cannot be run by accident; an
    ``opt_in`` one (live only) runs only when the customer sets ``enabled`` in its parameters."""
    entry = info(strategy_id)
    if entry.status not in ("ready", "opt_in") and (params or {}).get("enabled", Decimal(0)):
        raise ValueError(f"{strategy_id} is '{entry.status}' and cannot be enabled")
    return entry.cls(dict(params) if params else None, **kwargs)  # type: ignore[call-arg]


def factory(
    strategy_id: str, params: Mapping[str, Decimal] | None = None, **kwargs: Any
) -> Callable[[], Strategy]:
    return lambda: create(strategy_id, params, **kwargs)
