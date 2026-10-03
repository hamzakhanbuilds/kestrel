"""Seller ceilings: absolute maximums encoded in the license (SPEC §8.1).

A customer can tighten anything but can never exceed a ceiling, even by editing files:

* at load time, any customer limit above its ceiling makes the whole limits set invalid (the engine
  then approves nothing - :class:`CeilingViolationError`);
* at use time, the effective value is **always** ``min(customer limit, ceiling)``.

Task 5 builds licensing; here ceilings come from a signed file or an injected object.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from bot.core.types import PosDec
from bot.risk.errors import CeilingViolationError
from bot.risk.limits import OptionsPolicy, RiskLimits

__all__ = ["CEILING_FIELDS", "SellerCeilings", "ceiling_violations", "effective_limits"]

# RiskLimits fields that are "higher = riskier" and therefore capped by the seller.
CEILING_FIELDS: tuple[str, ...] = (
    "risk_per_trade_pct",
    "max_daily_loss_pct",
    "max_weekly_loss_pct",
    "max_drawdown_pct",
    "max_gross_exposure",
    "max_leverage",
    "max_open_positions",
    "max_per_instrument_pct",
    "max_per_cluster_pct",
    "max_orders_per_second",
    "max_orders_per_minute",
    "max_price_deviation_pct",
    "max_order_notional_pct",
    "max_adv_pct",
    "margin_safety_factor",
)


class SellerCeilings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    license_id: str | None = None
    risk_per_trade_pct: PosDec
    max_daily_loss_pct: PosDec
    max_weekly_loss_pct: PosDec
    max_drawdown_pct: PosDec
    max_gross_exposure: PosDec
    max_leverage: PosDec
    max_open_positions: int = Field(ge=1)
    max_per_instrument_pct: PosDec
    max_per_cluster_pct: PosDec
    max_orders_per_second: int = Field(ge=1)
    max_orders_per_minute: int = Field(ge=1)
    max_price_deviation_pct: PosDec
    max_order_notional_pct: PosDec
    max_adv_pct: PosDec
    margin_safety_factor: PosDec
    options_policy: OptionsPolicy = OptionsPolicy.SPREADS_ONLY
    ramp_up_required: bool = False  # True: customers cannot switch the live ramp-up off

    @classmethod
    def product_maximums(cls, license_id: str | None = None) -> SellerCeilings:
        """The product's hard maximums (the Aggressive profile plus generous fat-finger caps)."""
        return cls(
            license_id=license_id,
            risk_per_trade_pct=Decimal("1.0"),
            max_daily_loss_pct=Decimal(3),
            max_weekly_loss_pct=Decimal(6),
            max_drawdown_pct=Decimal(20),
            max_gross_exposure=Decimal("2.5"),
            max_leverage=Decimal(5),
            max_open_positions=20,
            max_per_instrument_pct=Decimal(25),
            max_per_cluster_pct=Decimal(50),
            max_orders_per_second=10,
            max_orders_per_minute=300,
            max_price_deviation_pct=Decimal(10),
            max_order_notional_pct=Decimal(50),
            max_adv_pct=Decimal(5),
            margin_safety_factor=Decimal("0.9"),
        )


def ceiling_violations(limits: RiskLimits, ceilings: SellerCeilings) -> list[str]:
    """Human-readable list of every customer limit that exceeds its ceiling."""
    problems: list[str] = []
    for name in CEILING_FIELDS:
        value, cap = getattr(limits, name), getattr(ceilings, name)
        if value > cap:
            problems.append(f"{name}={value} exceeds the seller ceiling {cap}")
    if (
        limits.max_net_exposure is not None
        and limits.max_net_exposure > ceilings.max_gross_exposure
    ):
        problems.append("max_net_exposure exceeds the seller ceiling for gross exposure")
    if limits.options_policy.rank > ceilings.options_policy.rank:
        problems.append(
            f"options_policy={limits.options_policy} exceeds the seller ceiling "
            f"{ceilings.options_policy}"
        )
    if ceilings.ramp_up_required and not limits.ramp_up_enabled:
        problems.append("the license requires the live ramp-up to stay enabled")
    return problems


def effective_limits(limits: RiskLimits, ceilings: SellerCeilings) -> RiskLimits:
    """``min(customer, ceiling)`` per capped field; raises if any value exceeds its ceiling."""
    problems = ceiling_violations(limits, ceilings)
    if problems:
        raise CeilingViolationError("; ".join(problems))
    updates: dict[str, Any] = {
        name: min(getattr(limits, name), getattr(ceilings, name)) for name in CEILING_FIELDS
    }
    if limits.options_policy.rank > ceilings.options_policy.rank:  # pragma: no cover - raised above
        updates["options_policy"] = ceilings.options_policy
    if ceilings.ramp_up_required:
        updates["ramp_up_enabled"] = True
    return RiskLimits.model_validate({**limits.model_dump(), **updates})
