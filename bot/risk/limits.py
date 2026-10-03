"""Risk limits and the built-in risk profiles (SPEC §8.2).

Percentages are written as percents (``Decimal("0.5")`` = 0.5 %).  Exposure and leverage are
multiples of equity (``Decimal("1.5")`` = 1.5x).  Every field is validated; a limits file with a
typo, a missing value or a nonsensical combination is rejected, and a rejected file means the
engine approves nothing.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from enum import StrEnum
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from bot.core.types import NonNegDec, PosDec
from bot.risk.errors import LimitsError

__all__ = [
    "OptionsPolicy",
    "ProfileName",
    "RiskLimits",
    "limits_from_mapping",
    "profile_limits",
]

_HUNDRED = Decimal(100)


class OptionsPolicy(StrEnum):
    OFF = "off"
    SPREADS_ONLY = "spreads_only"  # defined-risk spreads; never naked short options

    @property
    def rank(self) -> int:
        return {OptionsPolicy.OFF: 0, OptionsPolicy.SPREADS_ONLY: 1}[self]


class ProfileName(StrEnum):
    CONSERVATIVE = "conservative"
    BALANCED = "balanced"
    AGGRESSIVE = "aggressive"
    CUSTOM = "custom"


class RiskLimits(BaseModel):
    """Every configurable risk limit.  Defaults are the Balanced profile."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    profile: ProfileName = ProfileName.BALANCED

    # --- SPEC §8.2 table -------------------------------------------------------------------
    risk_per_trade_pct: PosDec = Decimal("0.5")
    max_daily_loss_pct: PosDec = Decimal(2)
    max_weekly_loss_pct: PosDec = Decimal(4)
    max_drawdown_pct: PosDec = Decimal(12)
    max_gross_exposure: PosDec = Decimal("1.5")
    max_net_exposure: PosDec | None = None  # None: same as gross
    max_leverage: PosDec = Decimal(3)
    max_open_positions: int = Field(default=12, ge=1)
    max_per_instrument_pct: PosDec = Decimal(15)
    max_per_cluster_pct: PosDec = Decimal(35)
    options_policy: OptionsPolicy = OptionsPolicy.SPREADS_ONLY

    # --- sizing multipliers (can only reduce size) ----------------------------------------
    ramp_up_enabled: bool = True
    ramp_up_days: int = Field(default=10, ge=0)
    ramp_up_multiplier: PosDec = Decimal("0.5")
    volatility_breaker_percentile: PosDec = Decimal(95)
    volatility_breaker_multiplier: PosDec = Decimal("0.5")
    kelly_fraction_cap: PosDec = Decimal("0.25")

    # --- stop sanity ----------------------------------------------------------------------
    min_stop_ticks: int = Field(default=2, ge=1)
    max_stop_atr_multiple: PosDec = Decimal(5)

    # --- fat-finger -----------------------------------------------------------------------
    max_price_deviation_pct: PosDec = Decimal(5)  # limit price vs last/mid
    max_order_notional_pct: PosDec = Decimal(25)  # of equity
    max_adv_pct: PosDec = Decimal(1)  # order quantity vs average daily volume
    min_average_daily_volume: NonNegDec = Decimal(0)

    # --- order rate -----------------------------------------------------------------------
    max_orders_per_second: int = Field(default=5, ge=1)
    max_orders_per_minute: int = Field(default=60, ge=1)
    jurisdiction_ops_cap: int | None = Field(default=None, ge=1)  # e.g. India self-registration
    duplicate_window_seconds: int = Field(default=10, ge=0)

    # --- margin ---------------------------------------------------------------------------
    margin_safety_factor: PosDec = Decimal("0.8")
    margin_warning_pct: PosDec = Decimal(70)
    margin_critical_pct: PosDec = Decimal(90)

    # --- events / sessions ----------------------------------------------------------------
    event_blackout_before_minutes: int = Field(default=30, ge=0)
    event_blackout_after_minutes: int = Field(default=15, ge=0)
    no_trade_open_minutes: int = Field(default=5, ge=0)
    no_trade_close_minutes: int = Field(default=5, ge=0)

    # --- breakers -------------------------------------------------------------------------
    consecutive_loss_limit: int = Field(default=4, ge=1)

    # --- universe / currency / correlation ------------------------------------------------
    instrument_whitelist: frozenset[str] = frozenset()  # empty: every instrument allowed
    instrument_blacklist: frozenset[str] = frozenset()
    currency_exposure_caps_pct: dict[str, PosDec] = Field(default_factory=dict)
    default_currency_exposure_cap_pct: PosDec = Decimal(100)  # any non-base currency
    correlation_threshold: PosDec = Decimal("0.7")
    assume_correlated_when_unknown: bool = True

    # --- freshness / timing ---------------------------------------------------------------
    equity_snapshot_max_age_seconds: int = Field(default=120, ge=1)
    stop_protection_grace_seconds: int = Field(default=10, ge=0)
    approval_ttl_seconds: int = Field(default=30, ge=1, le=300)
    clock_check_max_age_seconds: int = Field(default=7200, ge=60)

    @model_validator(mode="after")
    def _coherent(self) -> Self:
        def at_most(name: str, value: Decimal, cap: Decimal) -> None:
            if value > cap:
                raise ValueError(f"{name} must be <= {cap}")

        at_most("risk_per_trade_pct", self.risk_per_trade_pct, Decimal(10))
        for name in (
            "ramp_up_multiplier",
            "volatility_breaker_multiplier",
            "margin_safety_factor",
            "correlation_threshold",
        ):
            at_most(name, getattr(self, name), Decimal(1))
        at_most("kelly_fraction_cap", self.kelly_fraction_cap, Decimal("0.25"))
        at_most("volatility_breaker_percentile", self.volatility_breaker_percentile, _HUNDRED)
        for name in (
            "max_daily_loss_pct",
            "max_weekly_loss_pct",
            "max_drawdown_pct",
            "max_per_instrument_pct",
            "max_per_cluster_pct",
            "margin_critical_pct",
        ):
            at_most(name, getattr(self, name), _HUNDRED)
        if not self.max_daily_loss_pct <= self.max_weekly_loss_pct <= self.max_drawdown_pct:
            raise ValueError(
                "expected max_daily_loss_pct <= max_weekly_loss_pct <= max_drawdown_pct"
            )
        if self.risk_per_trade_pct > self.max_daily_loss_pct:
            raise ValueError("risk_per_trade_pct cannot exceed max_daily_loss_pct")
        if self.max_per_instrument_pct > self.max_per_cluster_pct:
            raise ValueError("max_per_instrument_pct cannot exceed max_per_cluster_pct")
        if self.margin_warning_pct >= self.margin_critical_pct:
            raise ValueError("margin_warning_pct must be below margin_critical_pct")
        if self.max_net_exposure is not None and self.max_net_exposure > self.max_gross_exposure:
            raise ValueError("max_net_exposure cannot exceed max_gross_exposure")
        if self.max_orders_per_second > self.max_orders_per_minute:
            raise ValueError("max_orders_per_second cannot exceed max_orders_per_minute")
        return self

    @property
    def net_exposure_cap(self) -> Decimal:
        return (
            self.max_net_exposure if self.max_net_exposure is not None else self.max_gross_exposure
        )

    @property
    def orders_per_second_cap(self) -> int:
        caps = [self.max_orders_per_second]
        if self.jurisdiction_ops_cap is not None:
            caps.append(self.jurisdiction_ops_cap)
        return min(caps)

    def currency_cap_pct(self, currency: str) -> Decimal:
        return self.currency_exposure_caps_pct.get(currency, self.default_currency_exposure_cap_pct)


_PROFILE_TABLE: dict[ProfileName, dict[str, Any]] = {
    ProfileName.CONSERVATIVE: {
        "risk_per_trade_pct": Decimal("0.25"),
        "max_daily_loss_pct": Decimal(1),
        "max_weekly_loss_pct": Decimal("2.5"),
        "max_drawdown_pct": Decimal(8),
        "max_gross_exposure": Decimal("1.0"),
        "max_leverage": Decimal(2),
        "max_open_positions": 8,
        "max_per_instrument_pct": Decimal(10),
        "max_per_cluster_pct": Decimal(25),
        "options_policy": OptionsPolicy.OFF,
    },
    ProfileName.BALANCED: {
        "risk_per_trade_pct": Decimal("0.5"),
        "max_daily_loss_pct": Decimal(2),
        "max_weekly_loss_pct": Decimal(4),
        "max_drawdown_pct": Decimal(12),
        "max_gross_exposure": Decimal("1.5"),
        "max_leverage": Decimal(3),
        "max_open_positions": 12,
        "max_per_instrument_pct": Decimal(15),
        "max_per_cluster_pct": Decimal(35),
        "options_policy": OptionsPolicy.SPREADS_ONLY,
    },
    ProfileName.AGGRESSIVE: {
        "risk_per_trade_pct": Decimal("1.0"),
        "max_daily_loss_pct": Decimal(3),
        "max_weekly_loss_pct": Decimal(6),
        "max_drawdown_pct": Decimal(20),
        "max_gross_exposure": Decimal("2.5"),
        "max_leverage": Decimal(5),
        "max_open_positions": 20,
        "max_per_instrument_pct": Decimal(25),
        "max_per_cluster_pct": Decimal(50),
        "options_policy": OptionsPolicy.SPREADS_ONLY,
    },
}


def profile_limits(name: ProfileName | str) -> RiskLimits:
    """The built-in limits for a profile (SPEC §8.2).  ``custom`` starts from Balanced."""
    profile = ProfileName(name)
    base = _PROFILE_TABLE.get(profile, _PROFILE_TABLE[ProfileName.BALANCED])
    return RiskLimits(profile=profile, **base)


def limits_from_mapping(data: Mapping[str, Any]) -> RiskLimits:
    """Build limits from a file's contents: the named profile's defaults, then overrides."""
    if not isinstance(data, Mapping):
        raise LimitsError("risk limits must be a mapping")
    profile = ProfileName(str(data.get("profile", ProfileName.BALANCED.value)))
    merged = {**profile_limits(profile).model_dump(), **dict(data)}
    try:
        return RiskLimits.model_validate(merged)
    except ValidationError as exc:
        raise LimitsError(f"invalid risk limits: {exc}") from exc
