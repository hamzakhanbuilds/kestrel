from __future__ import annotations

__all__ = [
    "AdapterBlockedError",
    "ApprovalRejectedError",
    "IllegalTransitionError",
    "NotAcceptingError",
    "OmsError",
    "PolicyViolationError",
    "SimulatedCrash",
]


class OmsError(RuntimeError):
    """Base class for OMS failures."""


class IllegalTransitionError(OmsError):
    def __init__(self, client_order_id: str, old: str, new: str) -> None:
        super().__init__(f"illegal order transition {old} -> {new} for {client_order_id}")
        self.client_order_id, self.old, self.new = client_order_id, old, new


class ApprovalRejectedError(OmsError):
    """The approval token was missing, forged, expired or already used."""


class NotAcceptingError(OmsError):
    """The OMS is not accepting new orders (start-up not finished, kill switch, token expired)."""


class AdapterBlockedError(OmsError):
    """The adapter is blocked (circuit open, reconciliation mismatch, session expired)."""


class PolicyViolationError(OmsError):
    """An order broke an OMS invariant (market entry, oversized protective order...)."""


class SimulatedCrash(BaseException):
    """Raised by the fault injector to emulate the process dying at a named point."""
