"""Seller-only signing code and issuance rules.  The private key never enters the customer build."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from bot.licensing.codec import (
    LICENSE_PREFIX,
    RELEASE_PREFIX,
    REVOCATION_PREFIX,
    b64e,
    canonical,
    signing_input,
    verify_license,
    verify_revocations,
)
from bot.licensing.models import (
    TIER_FEATURES,
    Branding,
    Feature,
    LicenseClaims,
    Tier,
)
from bot.risk.ceilings import SellerCeilings

__all__ = [
    "KeyPair",
    "build_claims",
    "generate_keypair",
    "load_private_key",
    "renew_claims",
    "revoke",
    "sign_license",
    "sign_release",
    "transfer_claims",
]


class KeyPair:
    def __init__(self, private: Ed25519PrivateKey) -> None:
        self.private = private
        self.public = private.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        self.kid = hashlib.sha256(self.public).hexdigest()[:8]


def generate_keypair() -> KeyPair:
    return KeyPair(Ed25519PrivateKey.generate())


def save_private_key(pair: KeyPair, path: Path) -> None:
    pem = pair.private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    fd = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
    )  # owner-only; refuses to overwrite
    with os.fdopen(fd, "wb") as handle:
        handle.write(pem)


def load_private_key(path: Path) -> KeyPair:
    if path.stat().st_mode & 0o077:
        raise PermissionError(f"{path} is readable by other users: chmod 600 it")
    key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("not an Ed25519 private key")
    return KeyPair(key)


def _sign(prefix: str, pair: KeyPair, payload: bytes) -> str:
    sig = pair.private.sign(signing_input(prefix, pair.kid, payload))
    return f"{prefix}.{pair.kid}.{b64e(payload)}.{b64e(sig)}"


def sign_license(claims: LicenseClaims, pair: KeyPair) -> str:
    text = _sign(LICENSE_PREFIX, pair, canonical(claims.model_dump(mode="json")))
    verify_license(text, {pair.kid: pair.public})  # never hand out something that does not verify
    return text


def build_claims(
    *,
    license_id: str,
    customer_id: str,
    tier: Tier,
    days: int,
    now: datetime | None = None,
    adapters: Sequence[str] | None = None,
    machine_ids: Sequence[str] = (),
    ceilings: SellerCeilings | None = None,
    jurisdictions: Sequence[str] = (),
    max_brokers: int | None = None,
    branding: Branding | None = None,
    grace_days: int = 14,
    transfers_allowed: int = 2,
    live_autonomy: bool = False,
) -> LicenseClaims:
    now = now or datetime.now(UTC)
    features = TIER_FEATURES[tier] | ({Feature.AI_AUTONOMY} if live_autonomy else frozenset())
    pro_up = tier is not Tier.STANDARD
    return LicenseClaims(
        license_id=license_id,
        customer_id=customer_id,
        tier=tier,
        issued_at=now,
        expires_at=now + timedelta(days=days),
        grace_days=grace_days,
        allowed_adapters=("*",) if pro_up and not adapters else tuple(adapters or ()),
        max_brokers=max_brokers
        if max_brokers is not None
        else (1 if tier is Tier.STANDARD else 99),
        max_accounts=10 if tier is Tier.ENTERPRISE else 1,
        features=features,
        ceilings=(ceilings or SellerCeilings.product_maximums()).model_copy(
            update={"license_id": license_id}
        ),
        seller_jurisdictions=tuple(jurisdictions),
        machine_ids=tuple(machine_ids),
        transfers_allowed=transfers_allowed,
        branding=branding,
    )


def renew_claims(
    old: LicenseClaims, *, new_license_id: str, days: int, now: datetime | None = None
) -> LicenseClaims:
    """A renewal starts from now (or from the old expiry if that is later) and keeps everything else."""
    now = now or datetime.now(UTC)
    start = max(now, old.expires_at) if old.expires_at > now else now
    return old.model_copy(
        update={
            "license_id": new_license_id,
            "issued_at": now,
            "expires_at": start + timedelta(days=days),
            "ceilings": old.ceilings.model_copy(update={"license_id": new_license_id}),
        }
    )


def transfer_claims(
    old: LicenseClaims, *, new_license_id: str, machine_id: str, now: datetime | None = None
) -> LicenseClaims:
    """Move a license to another machine; refused once the transfer allowance is used up."""
    if old.transfers_used >= old.transfers_allowed:
        raise ValueError(
            f"transfer allowance of {old.transfers_allowed} is used up for {old.customer_id}"
        )
    now = now or datetime.now(UTC)
    return old.model_copy(
        update={
            "license_id": new_license_id,
            "issued_at": now,
            "machine_ids": (machine_id,),
            "transfers_used": old.transfers_used + 1,
            "ceilings": old.ceilings.model_copy(update={"license_id": new_license_id}),
        }
    )


def revoke(
    existing_list: str | None,
    license_ids: Sequence[str],
    pair: KeyPair,
    now: datetime | None = None,
) -> str:
    """A signed revocation list = the previous list's ids plus ``license_ids`` (a newer list replaces the older)."""
    now = now or datetime.now(UTC)
    ids: set[str] = set(license_ids)
    if existing_list:
        ids |= set(verify_revocations(existing_list, {pair.kid: pair.public}).revoked)
    payload = canonical({"issued_at": now.isoformat(), "revoked": sorted(ids)})
    return _sign(REVOCATION_PREFIX, pair, payload)


def sign_release(manifest: dict[str, object], pair: KeyPair) -> str:
    """Signed text for a release manifest (see ``bot.updates``); the signature covers a domain tag no license shares."""
    return _sign(RELEASE_PREFIX, pair, canonical(manifest))
