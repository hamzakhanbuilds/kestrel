"""Defined-risk option spreads (SPEC §6 strategy 7, §8.3 check 14).

Only vertical spreads (one long and one short option: same underlying, expiry, type and
multiplier; different strikes) are supported.  Their maximum loss is known in advance and becomes
the risk amount used for sizing.  Naked short options are never approved.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from bot.core.enums import AssetClass, OptionType, Side
from bot.core.instruments import InstrumentSpec

__all__ = ["SpreadError", "SpreadLeg", "VerticalSpread", "vertical_max_loss_per_share"]


class SpreadError(ValueError):
    """The legs do not form a supported defined-risk spread."""


@dataclass(frozen=True)
class SpreadLeg:
    spec: InstrumentSpec
    side: Side
    limit_price: Decimal  # premium per share/unit


@dataclass(frozen=True)
class VerticalSpread:
    long_leg: SpreadLeg
    short_leg: SpreadLeg
    strategy_id: str
    strategy_version: str
    reason: str
    signal_id: str | None = None


def vertical_max_loss_per_share(spread: VerticalSpread) -> Decimal:
    """Worst-case loss per share at expiry (multiply by the contract multiplier for money)."""
    long_leg, short_leg = spread.long_leg, spread.short_leg
    lo, sh = long_leg.spec.instrument, short_leg.spec.instrument
    if long_leg.side is not Side.BUY or short_leg.side is not Side.SELL:
        raise SpreadError("a vertical spread needs one bought and one sold leg")
    if lo.asset_class is not AssetClass.OPTION or sh.asset_class is not AssetClass.OPTION:
        raise SpreadError("both legs must be options")
    if (lo.underlying, lo.expiry, lo.option_type, lo.exchange, lo.currency) != (
        sh.underlying,
        sh.expiry,
        sh.option_type,
        sh.exchange,
        sh.currency,
    ):
        raise SpreadError("legs must share underlying, expiry, option type, exchange and currency")
    if long_leg.spec.multiplier != short_leg.spec.multiplier:
        raise SpreadError("legs must have the same contract multiplier")
    if long_leg.limit_price < 0 or short_leg.limit_price < 0:
        raise SpreadError("option premiums cannot be negative")
    assert lo.strike is not None and sh.strike is not None
    if lo.strike == sh.strike:
        raise SpreadError("legs must have different strikes")
    width = abs(lo.strike - sh.strike)
    debit = long_leg.limit_price - short_leg.limit_price  # negative = net credit
    long_is_nearer_the_money = (
        lo.strike < sh.strike if lo.option_type is OptionType.CALL else lo.strike > sh.strike
    )
    max_loss = debit if long_is_nearer_the_money else width + debit
    if max_loss <= 0 or max_loss > width:
        raise SpreadError(f"implausible spread prices (max loss {max_loss}, width {width})")
    return max_loss
