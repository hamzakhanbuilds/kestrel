"""Jurisdiction defaults that land in the signed risk limits.

India: orders per second are capped *below* the 10-per-second self-registration threshold by default
(``compliance.india.ops_per_second``, at most 9).  The cap is written into the limits (``jurisdiction_ops_cap``), so the Risk
Engine enforces it for every order, and the compliance gate counts again as defence in depth.  The customer can tighten it;
nothing here ever loosens a limit.
"""

from __future__ import annotations

from bot.core.config import ComplianceSettings
from bot.risk.limits import RiskLimits

__all__ = ["apply_jurisdiction_defaults"]

INDIA_ADAPTERS = frozenset({"zerodha", "upstox", "angelone", "fyers", "dhan", "breeze", "kotakneo"})


def apply_jurisdiction_defaults(
    limits: RiskLimits,
    jurisdiction: str | None,
    settings: ComplianceSettings,
    *,
    adapters: tuple[str, ...] = (),
) -> RiskLimits:
    if jurisdiction == "IN" or any(a in INDIA_ADAPTERS for a in adapters):
        cap = settings.india.ops_per_second
        current = limits.jurisdiction_ops_cap
        return limits.model_copy(
            update={"jurisdiction_ops_cap": cap if current is None else min(current, cap)}
        )
    return limits
