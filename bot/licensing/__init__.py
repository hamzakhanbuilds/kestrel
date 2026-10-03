"""Licensing: signed license keys, machine binding, tiers and seller ceilings (SPEC section 16)."""

from bot.licensing.codec import RevocationList, verify_license, verify_revocations
from bot.licensing.errors import (
    BadSignatureError,
    LicenseError,
    MalformedLicenseError,
    NoTrustedKeyError,
)
from bot.licensing.machine import fingerprint_of, machine_fingerprint
from bot.licensing.manager import LicenseManager, LicenseStateName, LicenseStatus
from bot.licensing.models import (
    CORE_STRATEGY_IDS,
    TIER_FEATURES,
    Branding,
    Feature,
    LicenseClaims,
    Tier,
)

__all__ = [
    "CORE_STRATEGY_IDS",
    "TIER_FEATURES",
    "BadSignatureError",
    "Branding",
    "Feature",
    "LicenseClaims",
    "LicenseError",
    "LicenseManager",
    "LicenseStateName",
    "LicenseStatus",
    "MalformedLicenseError",
    "NoTrustedKeyError",
    "RevocationList",
    "Tier",
    "fingerprint_of",
    "machine_fingerprint",
    "verify_license",
    "verify_revocations",
]
