"""Tick-size tables, including price-dependent ticks (HKEX, TSE, LSE, ASX ...).

Rounding is exact (``Decimal``) and directional.  The safe direction for an order price is
*BUY: down, SELL: up* - a buyer never pays more, and a seller never accepts less, than the
strategy asked for (see :func:`safe_direction`).
"""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, ConfigDict, model_validator

from bot.core.decimals import RoundDirection, is_multiple_of, round_to_multiple
from bot.core.enums import Side
from bot.core.types import Dec, PosDec

__all__ = ["TickBand", "TickTable", "safe_direction"]


def safe_direction(side: Side) -> RoundDirection:
    """Rounding direction that never makes an order price worse for us than intended.

    BUY rounds DOWN (pay no more than intended); SELL rounds UP (receive no less).
    The same rule applies to stop triggers: rounding that way makes a protective stop fire
    earlier, never later.
    """
    return RoundDirection.DOWN if side is Side.BUY else RoundDirection.UP


class TickBand(BaseModel):
    """``tick`` applies to prices in ``[lower, next band's lower)``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    lower: Dec
    tick: PosDec


class TickTable(BaseModel):
    """Ordered price bands.  Prices below the first band use the first band's tick."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    bands: tuple[TickBand, ...]

    @model_validator(mode="after")
    def _validate(self) -> TickTable:
        if not self.bands:
            raise ValueError("a tick table needs at least one band")
        lowers = [b.lower for b in self.bands]
        if lowers != sorted(set(lowers)):
            raise ValueError("tick bands must have strictly increasing lower bounds")
        for band in self.bands:
            if not is_multiple_of(band.lower, band.tick):
                raise ValueError(
                    f"band lower bound {band.lower} is not a multiple of its tick {band.tick}; "
                    "a price on the boundary would be invalid"
                )
        return self

    @classmethod
    def flat(cls, tick: Decimal | str | int) -> TickTable:
        return cls(bands=(TickBand(lower=Decimal(0), tick=Decimal(tick)),))

    @classmethod
    def from_pairs(cls, pairs: list[tuple[str, str]]) -> TickTable:
        """Build from ``[(lower, tick), ...]`` strings - convenient for data files and tests."""
        return cls(bands=tuple(TickBand(lower=Decimal(lo), tick=Decimal(tk)) for lo, tk in pairs))

    def tick_for(self, price: Decimal) -> Decimal:
        """Tick size that applies at ``price``."""
        tick = self.bands[0].tick
        for band in self.bands:
            if price >= band.lower:
                tick = band.tick
            else:
                break
        return tick

    def is_valid(self, price: Decimal) -> bool:
        return is_multiple_of(price, self.tick_for(price))

    def round(self, price: Decimal, direction: RoundDirection) -> Decimal:
        """Round ``price`` onto a valid tick in ``direction``.  Always returns a valid price."""
        result = round_to_multiple(price, self.tick_for(price), direction)
        # Rounding up can land exactly on the next band's lower bound; re-check in that band.
        if not self.is_valid(result):
            result = round_to_multiple(result, self.tick_for(result), direction)
        if not self.is_valid(result):  # pragma: no cover - guarded by the table validator
            raise ArithmeticError(f"could not round {price} to a valid tick")
        return result

    def round_for_side(self, price: Decimal, side: Side) -> Decimal:
        return self.round(price, safe_direction(side))
