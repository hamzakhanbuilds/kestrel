"""Schema of the rule-pack data files (``rules/<pack>/exchanges*.yaml``)."""

from __future__ import annotations

from datetime import date, time
from decimal import Decimal
from enum import StrEnum
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from bot.core.currency import CurrencyCode
from bot.core.enums import AssetClass, OrderType, ProductType
from bot.core.ticks import TickBand, TickTable
from bot.core.types import NonNegDec, PosDec
from bot.markets.schedule import ScheduleDef

__all__ = ["ExchangeRules", "MisRules", "PackData", "ShortSaleRule"]


class ShortSaleRule(StrEnum):
    ALLOWED = "allowed"  # allowed if the instrument spec says it is shortable
    INTRADAY_ONLY = "intraday_only"  # only with an intraday product (India cash: MIS)
    NOT_ALLOWED = "not_allowed"


class MisRules(BaseModel):
    """Intraday (MIS) auto square-off handling (bug class #17)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    default_square_off: time
    # broker name -> square-off time, overriding the default (configurable by the seller)
    broker_square_off: dict[str, time] = Field(default_factory=dict)
    buffer_minutes: int = Field(default=10, ge=0)  # stop opening new MIS this long before


class ExchangeRules(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    currency: CurrencyCode
    timezone: str
    schedules: tuple[ScheduleDef, ...]
    order_types: frozenset[OrderType]
    # asset class -> [[lower_bound, tick], ...]  (fallback when the instrument spec has no table)
    tick_defaults: dict[AssetClass, tuple[tuple[NonNegDec, PosDec], ...]] = Field(
        default_factory=dict
    )
    settlement_days: dict[AssetClass, int] = Field(default_factory=dict)
    short_sale: dict[AssetClass, ShortSaleRule] = Field(default_factory=dict)
    default_short_sale: ShortSaleRule = ShortSaleRule.ALLOWED
    allowed_products: dict[AssetClass, frozenset[ProductType]] = Field(default_factory=dict)
    mis: MisRules | None = None
    # "prohibited": a position bought today cannot be sold today (China Stock Connect): it cannot be
    # protected on its entry day; compliance refuses entries unless the market is enabled
    day_trading: Literal["allowed", "prohibited"] = "allowed"
    daily_price_limit_pct: PosDec | None = (
        None  # exchange-wide daily limit used when the instrument master has none
    )
    # daily limit in currency units by previous close (Tokyo): [[lower bound of the close, limit]]
    daily_price_limit_table: tuple[tuple[NonNegDec, PosDec], ...] = ()
    # short-sale price test (US Rule 201, Japan's price restriction): once the price has fallen this
    # many percent below the previous close, a short sale must be a limit priced above the best bid
    # ("above_bid") or above both the best bid and the last trade ("above_last")
    short_sale_trigger_pct: PosDec | None = None
    short_sale_price_test: Literal["above_bid", "above_last"] = "above_bid"
    currency_underlyings: frozenset[str] = frozenset()  # derivatives on these are "currency"
    notes: str | None = None

    def daily_limit_for(self, prev_close: Decimal) -> Decimal | None:
        """The absolute daily limit for a previous close, from ``daily_price_limit_table``."""
        limit = None
        for lower, amount in self.daily_price_limit_table:
            if prev_close >= lower:
                limit = amount
        return limit

    def tick_table_default(self, asset_class: AssetClass) -> TickTable | None:
        pairs = self.tick_defaults.get(asset_class)
        if not pairs:
            return None
        return TickTable(bands=tuple(TickBand(lower=lo, tick=tk) for lo, tk in pairs))

    @model_validator(mode="after")
    def _schedules_unique(self) -> Self:
        ids = [s.id for s in self.schedules]
        if len(ids) != len(set(ids)):
            raise ValueError("schedule ids must be unique within an exchange")
        return self


class PackData(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = 1
    pack: str
    name: str
    effective_from: date
    source: str
    # True: values were compiled as a reference baseline and must be verified against the
    # exchange's current official rules before selling the product in that market.
    reference_baseline: bool = True
    exchanges: dict[str, ExchangeRules]
