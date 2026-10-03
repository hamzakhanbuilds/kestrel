from __future__ import annotations

__all__ = [
    "BadSignatureError",
    "LicenseError",
    "MalformedLicenseError",
    "NoTrustedKeyError",
]


class LicenseError(RuntimeError):
    """Base class: the license cannot be trusted (new entries are blocked; exits keep working)."""


class MalformedLicenseError(LicenseError):
    """The text is not a license (wrong prefix, bad encoding, wrong fields)."""


class BadSignatureError(LicenseError):
    """The signature does not verify under any trusted key: forged, edited or corrupted."""


class NoTrustedKeyError(LicenseError):
    """No product public key is configured, or the license names an unknown key id."""
