"""Approval tokens: the Risk Engine is the single chokepoint (SPEC §8.1, TASK 2 rule 3).

Every order the engine approves is wrapped in an :class:`ApprovedOrder` carrying a token::

    v1.<base64url(payload JSON)>.<hex HMAC-SHA256>

The payload binds **every order field that matters** (client order id, mode, instrument, side,
quantity, type, prices, time in force, product, reduce-only flag, strategy) plus a random nonce,
the issue time and a short expiry.  The HMAC key lives in the OS keychain.

The OMS (Task 3) must call :func:`require_valid_approval` immediately before sending.  It rejects
a token that is missing, forged, signed with another key, altered in any bound field, expired,
issued in the future, or already used (nonces are consumed atomically and persisted in the journal,
so a restart does not re-open a replay window).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict

from bot.core.dataio import dump_json, parse_json
from bot.core.journal import Journal
from bot.core.money import Money
from bot.core.orders import OrderRequest
from bot.core.types import Dec, UtcDatetime
from bot.risk.errors import ApprovalError, KeyUnavailableError
from bot.risk.keys import KeyProvider, key_fingerprint

__all__ = [
    "TOKEN_VERSION",
    "ApprovalIssuer",
    "ApprovalKind",
    "ApprovalVerification",
    "ApprovedOrder",
    "JournalNonceStore",
    "MemoryNonceStore",
    "NonceStore",
    "require_valid_approval",
    "verify_approval",
]

TOKEN_VERSION = "v1"  # noqa: S105 - format version, not a secret
_DOMAIN = b"bot-approval-v1\n"
_CLOCK_SKEW = timedelta(seconds=2)


class ApprovalKind(StrEnum):
    ENTRY = "entry"
    EXIT = "exit"
    FLATTEN = "flatten"  # kill switch
    SPREAD_LEG = "spread_leg"


class ApprovedOrder(BaseModel):
    """An order the Risk Engine approved.  Only this type may reach the OMS."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    request: OrderRequest
    token: str
    decision_id: str
    kind: ApprovalKind
    issued_at: UtcDatetime
    expires_at: UtcDatetime
    stop_price: Dec | None = None  # protective stop the OMS must place for entries
    target_price: Dec | None = None
    requires_slicing: bool = False  # quantity exceeds the exchange freeze quantity
    freeze_quantity: Dec | None = None
    group_id: str | None = None  # links spread legs
    risk_amount: Money | None = None  # base-currency loss at the stop (entries)


def _canon(value: Decimal | None) -> str | None:
    return None if value is None else format(value.normalize(), "f")


def _bound_fields(request: OrderRequest) -> dict[str, Any]:
    """The request fields a token is bound to (any change invalidates the token)."""
    return {
        "cid": request.client_order_id,
        "mode": request.mode.value,
        "ikey": request.instrument.key,
        "side": request.side.value,
        "qty": _canon(request.quantity),
        "otype": request.order_type.value,
        "lpx": _canon(request.limit_price),
        "spx": _canon(request.stop_price),
        "trail": _canon(request.trail_amount),
        "tif": request.time_in_force.value,
        "prod": request.product.value,
        "ro": request.reduce_only,
        "strat": request.strategy_id,
        "sver": request.strategy_version,
        "parent": request.parent_client_order_id,
        "acct": request.account_id,
        "bkt": request.basket_id,
    }


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _mac(key: bytes, signed_part: str) -> str:
    return hmac.new(key, _DOMAIN + signed_part.encode("ascii"), hashlib.sha256).hexdigest()


class ApprovalIssuer:
    """Creates tokens.  Held privately by the Risk Engine; never exposed to other modules."""

    def __init__(self, key_provider: KeyProvider) -> None:
        self._keys = key_provider

    def issue(
        self,
        request: OrderRequest,
        *,
        decision_id: str,
        kind: ApprovalKind,
        now: datetime,
        ttl: timedelta,
        stop_price: Decimal | None = None,
        target_price: Decimal | None = None,
        requires_slicing: bool = False,
        freeze_quantity: Decimal | None = None,
        group_id: str | None = None,
        risk_amount: Money | None = None,
    ) -> ApprovedOrder:
        key = self._keys.get_key()  # KeyUnavailableError propagates: the engine rejects
        expires = now + ttl
        payload = {
            **_bound_fields(request),
            "v": TOKEN_VERSION,
            "kid": key_fingerprint(key),
            "did": decision_id,
            "kind": kind.value,
            "grp": group_id,
            "nonce": secrets.token_hex(16),
            "iat": now.isoformat(),
            "exp": expires.isoformat(),
        }
        signed_part = f"{TOKEN_VERSION}.{_b64(dump_json(payload).encode())}"
        token = f"{signed_part}.{_mac(key, signed_part)}"
        return ApprovedOrder(
            request=request,
            token=token,
            decision_id=decision_id,
            kind=kind,
            issued_at=now,
            expires_at=expires,
            stop_price=stop_price,
            target_price=target_price,
            requires_slicing=requires_slicing,
            freeze_quantity=freeze_quantity,
            group_id=group_id,
            risk_amount=risk_amount,
        )


class NonceStore(Protocol):
    def consume(self, nonce: str, client_order_id: str, expires_at: datetime) -> bool:
        """Mark ``nonce`` used; ``False`` if it had been used before."""
        ...


class MemoryNonceStore:
    """Single-process store (tests, backtests).  Use :class:`JournalNonceStore` in LIVE/PAPER."""

    def __init__(self) -> None:
        self._used: set[str] = set()
        self._lock = threading.Lock()

    def consume(self, nonce: str, client_order_id: str, expires_at: datetime) -> bool:
        with self._lock:
            if nonce in self._used:
                return False
            self._used.add(nonce)
            return True


class JournalNonceStore:
    """Persists consumed nonces in the journal DB, so a replay fails even after a restart."""

    def __init__(self, journal: Journal) -> None:
        self._journal = journal

    def consume(self, nonce: str, client_order_id: str, expires_at: datetime) -> bool:
        return self._journal.consume_nonce(nonce, client_order_id, expires_at)


@dataclass(frozen=True)
class ApprovalVerification:
    ok: bool
    reason: str
    decision_id: str | None = None


def _fail(reason: str, decision_id: str | None = None) -> ApprovalVerification:
    return ApprovalVerification(False, reason, decision_id)


def verify_approval(  # noqa: PLR0911, PLR0912 - one early return per failure mode (auditable)
    approved: ApprovedOrder | None,
    *,
    key_provider: KeyProvider,
    now: datetime,
    nonce_store: NonceStore,
    consume: bool = True,
) -> ApprovalVerification:
    """Check an approval token against the order it travels with.

    Pass ``consume=False`` only for a *read-only* pre-check; the check right before sending must
    consume the nonce so the token cannot be used twice.
    """
    if approved is None or not isinstance(approved, ApprovedOrder):
        return _fail("no Risk Engine approval")
    parts = approved.token.split(".")
    if len(parts) != 3 or parts[0] != TOKEN_VERSION:
        return _fail("malformed approval token")
    signed_part = f"{parts[0]}.{parts[1]}"
    try:
        key = key_provider.get_key()
    except KeyUnavailableError as exc:
        return _fail(f"approval key unavailable: {exc}")
    if not hmac.compare_digest(parts[2], _mac(key, signed_part)):
        return _fail("approval token signature is invalid (forged or signed with another key)")
    try:
        payload = parse_json(_unb64(parts[1]).decode("utf-8"))
    except (ValueError, binascii.Error, UnicodeDecodeError):
        return _fail("approval token payload is unreadable")
    if not isinstance(payload, dict):
        return _fail("approval token payload is unreadable")
    decision_id = payload.get("did")
    if payload.get("kid") != key_fingerprint(key):
        return _fail("approval token key id mismatch", decision_id)
    bound = _bound_fields(approved.request)
    changed = sorted(name for name, value in bound.items() if payload.get(name) != value)
    if changed:
        return _fail(f"order was altered after approval: {', '.join(changed)}", decision_id)
    if payload.get("did") != approved.decision_id or payload.get("kind") != approved.kind.value:
        return _fail("approval metadata does not match the token", decision_id)
    try:
        issued = datetime.fromisoformat(payload["iat"])
        expires = datetime.fromisoformat(payload["exp"])
    except (KeyError, TypeError, ValueError):
        return _fail("approval token has no valid timestamps", decision_id)
    if issued - now > _CLOCK_SKEW:
        return _fail("approval token was issued in the future (clock problem)", decision_id)
    if now >= expires:
        return _fail("approval token has expired", decision_id)
    nonce = payload.get("nonce")
    if not isinstance(nonce, str) or not nonce:
        return _fail("approval token has no nonce", decision_id)
    if consume and not nonce_store.consume(nonce, approved.request.client_order_id, expires):
        return _fail("approval token was already used", decision_id)
    return ApprovalVerification(True, "valid", decision_id)


def require_valid_approval(
    approved: ApprovedOrder | None,
    *,
    key_provider: KeyProvider,
    now: datetime,
    nonce_store: NonceStore,
) -> ApprovedOrder:
    """The OMS gate: return the approved order or raise :class:`ApprovalError`."""
    result = verify_approval(approved, key_provider=key_provider, now=now, nonce_store=nonce_store)
    if not result.ok or approved is None:
        raise ApprovalError(result.reason)
    return approved
