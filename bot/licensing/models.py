"""License claims, tiers and features (SPEC section 16)."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from bot.risk.ceilings import SellerCeilings

__all__ = [
    "CORE_STRATEGY_IDS",
    "TIER_FEATURES",
    "Branding",
    "Feature",
    "LicenseClaims",
    "Tier",
]

# Strategies available in the Standard tier (the rest of the library needs FULL_STRATEGY_LIBRARY).
CORE_STRATEGY_IDS = frozenset({"trend_following", "mean_reversion", "opening_range_breakout"})


class Tier(StrEnum):
    STANDARD = "standard"
    PRO = "pro"
    ENTERPRISE = "enterprise"


class Feature(StrEnum):
    CORE_STRATEGIES = "core_strategies"
    FULL_STRATEGY_LIBRARY = "full_strategy_library"
    DASHBOARD = "dashboard"
    TELEGRAM = "telegram"
    ALL_ADAPTERS = "all_adapters"
    LEARNING_LOOP = "learning_loop"
    AI_LAYER = "ai_layer"
    MULTI_ACCOUNT = "multi_account"
    WHITE_LABEL = "white_label"
    PRIORITY_SUPPORT = "priority_support"
    # The AI desk may send real-money trades without asking about each one.  In no tier: the seller
    # adds it to one license by hand.  Without it, a person approves every real-money trade.
    AI_AUTONOMY = "ai_autonomy"


_STANDARD = frozenset({Feature.CORE_STRATEGIES, Feature.DASHBOARD, Feature.TELEGRAM})
_PRO = _STANDARD | {
    Feature.FULL_STRATEGY_LIBRARY,
    Feature.ALL_ADAPTERS,
    Feature.LEARNING_LOOP,
    Feature.AI_LAYER,
}
TIER_FEATURES: dict[Tier, frozenset[Feature]] = {
    Tier.STANDARD: _STANDARD,
    Tier.PRO: _PRO,
    Tier.ENTERPRISE: _PRO | {Feature.MULTI_ACCOUNT, Feature.WHITE_LABEL, Feature.PRIORITY_SUPPORT},
}


class Branding(BaseModel):
    """White-label presentation (Enterprise only)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    product_name: str = Field(min_length=1, max_length=60)
    support_contact: str | None = Field(default=None, max_length=200)


class LicenseClaims(BaseModel):
    """Everything the seller signs.  Frozen: a verified license is never edited in place."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: int = 1
    license_id: str = Field(min_length=3, max_length=64)
    customer_id: str = Field(min_length=1, max_length=64)
    tier: Tier
    issued_at: datetime
    expires_at: datetime
    grace_days: int = Field(default=14, ge=0, le=90)
    allowed_adapters: tuple[str, ...] = ("*",)
    max_brokers: int = Field(default=1, ge=1)
    max_accounts: int = Field(default=1, ge=1)
    features: frozenset[Feature]
    ceilings: SellerCeilings
    seller_jurisdictions: tuple[str, ...] = ()
    machine_ids: tuple[str, ...] = ()  # hashed fingerprints this license is bound to
    transfers_used: int = Field(default=0, ge=0)
    transfers_allowed: int = Field(default=2, ge=0)
    branding: Branding | None = None

    @field_validator("issued_at", "expires_at")
    @classmethod
    def _aware(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ValueError("license times must be timezone-aware")
        return v

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.expires_at <= self.issued_at:
            raise ValueError("license expires before it was issued")
        if self.ceilings.license_id != self.license_id:
            raise ValueError("ceilings are not stamped with this license id")
        if not self.features <= TIER_FEATURES[Tier.ENTERPRISE] | {Feature.AI_AUTONOMY}:
            raise ValueError("unknown features")
        if self.tier is Tier.STANDARD and self.max_brokers != 1:
            raise ValueError("the Standard tier is limited to one broker")
        if "*" in self.allowed_adapters and Feature.ALL_ADAPTERS not in self.features:
            raise ValueError("all adapters requires the all_adapters feature")
        if self.branding is not None and Feature.WHITE_LABEL not in self.features:
            raise ValueError("branding requires the white-label feature")
        if self.transfers_used > self.transfers_allowed:
            raise ValueError("more transfers used than allowed")
        return self

    @classmethod
    def tier_features(cls, tier: Tier) -> frozenset[Feature]:
        return TIER_FEATURES[tier]

    def allows_adapter(self, name: str) -> bool:
        return "*" in self.allowed_adapters or name in self.allowed_adapters
