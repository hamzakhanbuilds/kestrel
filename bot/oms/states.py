"""The order state machine (SPEC §9.1).  Illegal transitions raise; the caller alerts."""

from __future__ import annotations

from bot.core.enums import OrderStatus
from bot.oms.errors import IllegalTransitionError

__all__ = ["LEGAL", "check_transition", "is_legal"]

S = OrderStatus
_WORKING = {S.ACKNOWLEDGED, S.PARTIALLY_FILLED}
_TERMINAL = {S.FILLED, S.CANCELLED, S.REJECTED, S.EXPIRED}

LEGAL: dict[OrderStatus, frozenset[OrderStatus]] = {
    S.PENDING_RISK: frozenset({S.APPROVED, S.REJECTED}),
    S.APPROVED: frozenset({S.SUBMITTING, S.REJECTED, S.CANCELLED}),
    S.SUBMITTING: frozenset(
        {
            S.ACKNOWLEDGED,
            S.PARTIALLY_FILLED,
            S.FILLED,
            S.REJECTED,
            S.CANCELLED,
            S.EXPIRED,
            S.UNKNOWN,
        }
    ),
    S.ACKNOWLEDGED: frozenset(
        {S.PARTIALLY_FILLED, S.FILLED, S.CANCELLED, S.REJECTED, S.EXPIRED, S.UNKNOWN}
    ),
    S.PARTIALLY_FILLED: frozenset(
        {S.PARTIALLY_FILLED, S.FILLED, S.CANCELLED, S.EXPIRED, S.UNKNOWN}
    ),
    # UNKNOWN is resolved by asking the broker: it can become anything the broker reports,
    # including "never arrived" (REJECTED: not sent) and "back to SUBMITTING" for a safe resend.
    S.UNKNOWN: frozenset(
        {
            S.SUBMITTING,
            S.ACKNOWLEDGED,
            S.PARTIALLY_FILLED,
            S.FILLED,
            S.CANCELLED,
            S.REJECTED,
            S.EXPIRED,
        }
    ),
    S.FILLED: frozenset(),
    S.CANCELLED: frozenset(),
    S.REJECTED: frozenset(),
    S.EXPIRED: frozenset(),
}
assert set(LEGAL) == set(OrderStatus), "every status needs an entry"


def is_legal(old: OrderStatus, new: OrderStatus) -> bool:
    return new in LEGAL[old]


def check_transition(client_order_id: str, old: OrderStatus, new: OrderStatus) -> None:
    if old is new:
        return  # a no-op is not a transition
    if new not in LEGAL[old]:
        raise IllegalTransitionError(client_order_id, old.value, new.value)
