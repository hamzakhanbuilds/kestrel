"""Versioned fee and tax models loaded from data files (never hard-coded).

A fee file holds several dated *versions*.  Each version has an ``effective_from`` (and an
optional ``effective_to``) and a ``source`` note, so a rate change is a new entry rather than a
code change - the seller updates the file as described in ``docs/rules-data-updates.md``.

Charges are computed in order; a charge with ``basis: charges`` (GST) is a percentage of the
sum of earlier charges named in ``of``.  Every line is rounded to its ``round_to`` step (default:
the currency's minor unit) using half-up rounding, as Indian and US brokers' contract notes do.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from bot.core.currency import CurrencyCode, minor_unit_step
from bot.core.decimals import ZERO
from bot.core.enums import Side
from bot.core.money import Money
from bot.core.types import NonNegDec, PosDec

__all__ = [
    "BrokerageProfile",
    "BrokerageRule",
    "Charge",
    "FeeBreakdown",
    "FeeContext",
    "FeeLine",
    "FeeRulesMissingError",
    "FeeSchedule",
    "FeeVersion",
]

_HUNDRED = Decimal(100)


class FeeRulesMissingError(LookupError):
    """No fee version is effective on the requested date."""


class ChargeBasis(StrEnum):
    TURNOVER = "turnover"  # price x quantity x multiplier (for options: the premium)
    QUANTITY = "quantity"  # per share / per contract
    ORDER = "order"  # flat per order
    CHARGES = "charges"  # percentage of other charges (GST)


class BrokerageType(StrEnum):
    FLAT = "flat"
    PCT = "pct"
    PCT_CAPPED = "pct_capped"  # min(pct of turnover, cap)
    PER_UNIT = "per_unit"


class BrokerageRule(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: BrokerageType
    amount: NonNegDec | None = None  # flat amount or per-unit amount
    pct: NonNegDec | None = None  # percent of turnover
    cap: NonNegDec | None = None
    minimum: NonNegDec | None = None

    @model_validator(mode="after")
    def _needs(self) -> Self:
        if self.type in (BrokerageType.FLAT, BrokerageType.PER_UNIT) and self.amount is None:
            raise ValueError(f"{self.type} brokerage needs amount")
        if self.type in (BrokerageType.PCT, BrokerageType.PCT_CAPPED) and self.pct is None:
            raise ValueError(f"{self.type} brokerage needs pct")
        if self.type is BrokerageType.PCT_CAPPED and self.cap is None:
            raise ValueError("pct_capped brokerage needs cap")
        return self


class BrokerageProfile(BaseModel):
    """A broker's commission schedule by segment (configured by the customer/seller)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    segments: dict[str, BrokerageRule] = Field(default_factory=dict)
    default: BrokerageRule | None = None


class Charge(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    name: str
    basis: ChargeBasis
    segments: frozenset[str] | None = None  # None: every segment
    exchanges: frozenset[str] | None = None  # None: every exchange
    sides: frozenset[Side] = frozenset({Side.BUY, Side.SELL})
    rate_pct: NonNegDec | None = None
    rate_fixed: NonNegDec | None = None
    of: tuple[str, ...] = ()
    minimum: NonNegDec | None = None
    maximum: NonNegDec | None = None
    round_to: PosDec | None = None

    @model_validator(mode="after")
    def _needs(self) -> Self:
        if self.basis is ChargeBasis.CHARGES:
            if not self.of or self.rate_pct is None:
                raise ValueError(f"charge {self.id}: basis 'charges' needs 'of' and rate_pct")
        elif self.basis is ChargeBasis.TURNOVER:
            if self.rate_pct is None:
                raise ValueError(f"charge {self.id}: basis 'turnover' needs rate_pct")
        elif self.rate_fixed is None:
            raise ValueError(f"charge {self.id}: basis '{self.basis}' needs rate_fixed")
        return self


class FeeVersion(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    effective_from: date
    effective_to: date | None = None
    source: str
    currency: CurrencyCode
    charges: tuple[Charge, ...] = ()
    brokerage_profiles: dict[str, BrokerageProfile] = Field(default_factory=dict)

    def effective_on(self, day: date) -> bool:
        return self.effective_from <= day and (
            self.effective_to is None or day <= self.effective_to
        )


@dataclass(frozen=True)
class FeeContext:
    segment: str
    exchange: str
    side: Side
    quantity: Decimal
    price: Decimal
    multiplier: Decimal = Decimal(1)
    price_divisor: Decimal = Decimal(1)
    brokerage_profile: str | None = None

    @property
    def turnover(self) -> Decimal:
        return self.price * self.quantity * self.multiplier / self.price_divisor


@dataclass(frozen=True)
class FeeLine:
    id: str
    name: str
    amount: Money


@dataclass(frozen=True)
class FeeBreakdown:
    lines: tuple[FeeLine, ...]
    total: Money
    version_effective_from: date
    source: str

    def amount(self, line_id: str) -> Money:
        for line in self.lines:
            if line.id == line_id:
                return line.amount
        return Money.zero(self.total.currency)


class FeeSchedule(BaseModel):
    """All dated fee versions for one rule pack."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = 1
    pack: str
    versions: tuple[FeeVersion, ...]

    def version_for(self, day: date) -> FeeVersion:
        candidates = [v for v in self.versions if v.effective_on(day)]
        if not candidates:
            raise FeeRulesMissingError(
                f"no '{self.pack}' fee rules are effective on {day}; update the fee data file"
            )
        return max(candidates, key=lambda v: v.effective_from)

    def covered_until(self, day: date) -> date | None:
        """Last day with fee rules, following the versions on from ``day`` (``None``: no end).

        Raises ``FeeRulesMissingError`` if nothing covers ``day`` itself."""
        self.version_for(day)
        current = day
        while True:
            candidates = [v for v in self.versions if v.effective_on(current)]
            if not candidates:
                return current - timedelta(days=1)
            version = max(candidates, key=lambda v: v.effective_from)
            if version.effective_to is None:
                return None
            current = version.effective_to + timedelta(days=1)

    def compute(self, ctx: FeeContext, on: date) -> FeeBreakdown:
        """Fees for one execution.  Raises if no version is effective or the profile is unknown."""
        version = self.version_for(on)
        step = minor_unit_step(version.currency)
        lines: list[FeeLine] = []
        amounts: dict[str, Decimal] = {}

        def add(line_id: str, name: str, value: Decimal, round_to: Decimal | None) -> None:
            rounded = value.quantize(round_to or step, rounding=ROUND_HALF_UP)
            amounts[line_id] = rounded
            lines.append(FeeLine(line_id, name, Money(amount=rounded, currency=version.currency)))

        profile_name = ctx.brokerage_profile or "default"
        profile = version.brokerage_profiles.get(profile_name)
        if profile is None and ctx.brokerage_profile is not None:
            raise KeyError(f"unknown brokerage profile '{ctx.brokerage_profile}'")
        rule = None
        if profile is not None:
            rule = profile.segments.get(ctx.segment, profile.default)
        add("brokerage", "Brokerage", _brokerage(rule, ctx), None)

        for charge in version.charges:
            if charge.segments is not None and ctx.segment not in charge.segments:
                continue
            if charge.exchanges is not None and ctx.exchange not in charge.exchanges:
                continue
            if ctx.side not in charge.sides:
                continue
            value = _charge_value(charge, ctx, amounts)
            if charge.minimum is not None:
                value = max(value, charge.minimum)
            if charge.maximum is not None:
                value = min(value, charge.maximum)
            add(charge.id, charge.name, value, charge.round_to)

        total = Money.total((line.amount for line in lines), version.currency)
        return FeeBreakdown(tuple(lines), total, version.effective_from, version.source)


def _brokerage(rule: BrokerageRule | None, ctx: FeeContext) -> Decimal:
    if rule is None:
        return ZERO
    if rule.type is BrokerageType.FLAT:
        value = rule.amount or ZERO
    elif rule.type is BrokerageType.PER_UNIT:
        value = (rule.amount or ZERO) * ctx.quantity
    else:
        value = ctx.turnover * (rule.pct or ZERO) / _HUNDRED
        if rule.type is BrokerageType.PCT_CAPPED and rule.cap is not None:
            value = min(value, rule.cap)
    if rule.minimum is not None:
        value = max(value, rule.minimum)
    return value


def _charge_value(charge: Charge, ctx: FeeContext, amounts: dict[str, Decimal]) -> Decimal:
    if charge.basis is ChargeBasis.TURNOVER:
        return ctx.turnover * (charge.rate_pct or ZERO) / _HUNDRED
    if charge.basis is ChargeBasis.QUANTITY:
        return ctx.quantity * (charge.rate_fixed or ZERO)
    if charge.basis is ChargeBasis.ORDER:
        return charge.rate_fixed or ZERO
    base = sum((amounts.get(line_id, ZERO) for line_id in charge.of), ZERO)
    return base * (charge.rate_pct or ZERO) / _HUNDRED
