"""Risk Engine exceptions.  Each one means *reject*; none is ever turned into an approval."""

from __future__ import annotations

__all__ = [
    "ApprovalError",
    "CeilingViolationError",
    "ForbiddenCallerError",
    "KeyUnavailableError",
    "LimitsError",
    "LimitsIntegrityError",
    "RiskError",
    "StateError",
]


class RiskError(RuntimeError):
    """Base class for Risk Engine failures."""


class KeyUnavailableError(RiskError):
    """A signing/approval key could not be obtained (e.g. the OS keychain is unavailable)."""


class ForbiddenCallerError(RiskError, PermissionError):
    """Code in a package that must never touch risk keys or limits tried to (AI, learning loop)."""


class LimitsError(RiskError):
    """Risk limits are missing, malformed or otherwise unusable."""


class LimitsIntegrityError(LimitsError):
    """The limits (or ceilings) file does not match its signature, or the signature is missing."""


class CeilingViolationError(LimitsError):
    """A customer limit exceeds the seller ceiling from the license."""


class ApprovalError(RiskError):
    """An approval token is missing, forged, altered, expired or already used."""


class StateError(RiskError):
    """Persisted risk state (breakers, kill switch) could not be read or written."""
