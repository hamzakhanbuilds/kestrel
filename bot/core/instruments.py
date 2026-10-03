"""Instrument identity and trading specification.

* :class:`Instrument` - *what* is being traded (identity only; stable, hashable).
* :class:`InstrumentSpec` - *how* it trades today (tick table, lot size, multiplier, freeze
  quantity, price band, flags).  Specs come from the daily instrument master; nothing here is
  hard-coded (bug class #6).
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from bot.core.currency import CurrencyCode
from bot.core.enums import AssetClass, OptionType
from bot.core.money import Money
from bot.core.ticks import TickTable
from bot.core.types import Dec, PosDec

__all__ = ["Instrument", "InstrumentSpec", "PriceBand", "is_valid_isin"]

_SYMBOL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._&/\-+ ]{0,63}$")
_ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")


def is_valid_isin(isin: str) -> bool:
    """ISIN format plus Luhn check digit (ISO 6166)."""
    if not _ISIN_RE.match(isin):
        return False
    digits = "".join(str(int(ch, 36)) for ch in isin)
    total = 0
    for index, ch in enumerate(reversed(digits)):
        n = int(ch)
        if index % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


class Instrument(BaseModel):
    """Identity of a tradable instrument.  ``key`` is unique across the whole system."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    symbol: str
    exchange: str  # MIC (XNSE, XNYS ...) or a pseudo-venue such as CRYPTO / FOREX
    asset_class: AssetClass
    currency: CurrencyCode
    underlying: str | None = None
    expiry: date | None = None
    strike: Dec | None = None
    option_type: OptionType | None = None

    @field_validator("symbol")
    @classmethod
    def _symbol(cls, v: str) -> str:
        v = v.strip()
        if not _SYMBOL_RE.match(v):
            raise ValueError(f"invalid symbol: {v!r}")
        return v

    @field_validator("exchange")
    @classmethod
    def _exchange(cls, v: str) -> str:
        v = v.strip().upper()
        if not re.fullmatch(r"[A-Z0-9_]{2,12}", v):
            raise ValueError(f"invalid exchange code: {v!r}")
        return v

    @model_validator(mode="after")
    def _derivative_fields(self) -> Self:
        ac = self.asset_class
        if ac is AssetClass.OPTION:
            if self.expiry is None or self.strike is None or self.option_type is None:
                raise ValueError("options require expiry, strike and option_type")
            if self.strike <= 0:
                raise ValueError("option strike must be positive")
        elif ac is AssetClass.FUTURE:
            if self.expiry is None and self.underlying is None:
                raise ValueError("futures require an expiry (or an underlying for perpetuals)")
            if self.strike is not None or self.option_type is not None:
                raise ValueError("futures cannot have strike/option_type")
        elif self.strike is not None or self.option_type is not None or self.expiry is not None:
            raise ValueError(f"{ac} cannot carry expiry/strike/option_type")
        return self

    @property
    def key(self) -> str:
        """Globally unique key, e.g. ``XNSE:RELIANCE``."""
        return f"{self.exchange}:{self.symbol}"

    def __str__(self) -> str:
        return self.key


class PriceBand(BaseModel):
    """Absolute allowed price range (circuit filter / dynamic price band / LULD)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    lower: Dec | None = None
    upper: Dec | None = None

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.lower is not None and self.upper is not None and self.lower > self.upper:
            raise ValueError("price band lower bound exceeds upper bound")
        return self

    def contains(self, price: Decimal) -> bool:
        return (self.lower is None or price >= self.lower) and (
            self.upper is None or price <= self.upper
        )


class InstrumentSpec(BaseModel):
    """Trading specification for one instrument, as of ``as_of``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    instrument: Instrument
    name: str | None = None
    isin: str | None = None
    tokens: dict[str, str] = Field(default_factory=dict)  # source/broker name -> native token
    lot_size: PosDec = Decimal(1)
    qty_step: PosDec | None = None  # increment for fractional instruments; defaults to lot_size
    min_quantity: PosDec | None = None
    multiplier: PosDec = Decimal(1)  # contract multiplier (futures/options)
    price_divisor: PosDec = Decimal(1)  # prices quoted in 1/divisor of currency (LSE pence: 100)
    tick_table: TickTable | None = None
    freeze_quantity: PosDec | None = None  # max quantity per order (exchange freeze limit)
    price_band: PriceBand | None = None  # static absolute band, if published
    circuit_pct: PosDec | None = None  # daily circuit limit, percent of previous close
    liquidity_band: int | None = None  # venue liquidity bucket that selects the tick regime
    is_tradable: bool = True
    allows_short: bool = False
    allows_negative_price: bool = False
    allows_fractional: bool = False
    as_of: date | None = None
    source: str | None = None

    @field_validator("isin")
    @classmethod
    def _isin(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip().upper()
        if not is_valid_isin(v):
            raise ValueError(f"invalid ISIN: {v!r}")
        return v

    @model_validator(mode="after")
    def _quantities(self) -> Self:
        if self.freeze_quantity is not None and self.freeze_quantity < self.lot_size:
            raise ValueError("freeze quantity is smaller than one lot")
        if self.min_quantity is not None and self.min_quantity < (self.qty_step or self.lot_size):
            raise ValueError("min_quantity is smaller than the quantity step")
        return self

    @property
    def key(self) -> str:
        return self.instrument.key

    @property
    def quantity_step(self) -> Decimal:
        """Smallest order-quantity increment: ``qty_step`` if fractional, else the lot size."""
        return self.qty_step if self.qty_step is not None else self.lot_size

    def notional(self, price: Decimal, quantity: Decimal) -> Money:
        """Notional value in the instrument's currency (handles multiplier and pence quoting)."""
        amount = price * quantity * self.multiplier / self.price_divisor
        return Money(amount=amount, currency=self.instrument.currency)
