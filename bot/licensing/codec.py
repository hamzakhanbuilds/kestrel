"""License and revocation-list text formats: ``BLK1.<kid>.<payload>.<signature>`` (Ed25519).

Only *verification* lives in the customer package.  Signing (and the private key) belongs to the seller's tooling
(``tools/seller``); a test asserts that no private-key code is shipped in ``bot/``.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import ValidationError

from bot.core.dataio import dump_json, parse_json
from bot.licensing.errors import (
    BadSignatureError,
    MalformedLicenseError,
    NoTrustedKeyError,
)
from bot.licensing.models import LicenseClaims

__all__ = [
    "LICENSE_PREFIX",
    "RELEASE_PREFIX",
    "REVOCATION_PREFIX",
    "RevocationList",
    "SignedText",
    "b64d",
    "b64e",
    "canonical",
    "signing_input",
    "split_signed",
    "verify_license",
    "verify_revocations",
    "verify_signed_payload",
]

LICENSE_PREFIX, REVOCATION_PREFIX, RELEASE_PREFIX = "BLK1", "BLR1", "BRL1"
_DOMAIN = {
    LICENSE_PREFIX: b"bot-license-v1\x00",
    REVOCATION_PREFIX: b"bot-revocations-v1\x00",
    RELEASE_PREFIX: b"bot-release-v1\x00",  # a release signature can never be replayed as a license
}


def b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def b64d(text: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError) as exc:
        raise MalformedLicenseError("not valid base64") from exc


def canonical(payload: Mapping[str, Any]) -> bytes:
    """Deterministic bytes for signing (sorted keys, Decimals as strings)."""
    return dump_json(payload).encode()


def signing_input(prefix: str, kid: str, payload: bytes) -> bytes:
    return _DOMAIN[prefix] + kid.encode() + b"\x00" + payload


@dataclass(frozen=True)
class SignedText:
    prefix: str
    kid: str
    payload: bytes
    signature: bytes


def split_signed(text: str, prefix: str) -> SignedText:
    parts = "".join(text.split()).split(".")
    if len(parts) != 4 or parts[0] != prefix:
        raise MalformedLicenseError(f"expected {prefix}.<key id>.<payload>.<signature>")
    return SignedText(prefix, parts[1], b64d(parts[2]), b64d(parts[3]))


def _verify(signed: SignedText, keys: Mapping[str, bytes]) -> None:
    if not keys:
        raise NoTrustedKeyError("this build has no product public key configured")
    raw = keys.get(signed.kid)
    if raw is None:
        raise NoTrustedKeyError(f"unknown license key id {signed.kid!r}")
    try:
        Ed25519PublicKey.from_public_bytes(raw).verify(
            signed.signature, signing_input(signed.prefix, signed.kid, signed.payload)
        )
    except (InvalidSignature, ValueError) as exc:
        raise BadSignatureError(
            "the signature does not match: the text was edited or forged"
        ) from exc


def verify_signed_payload(text: str, prefix: str, keys: Mapping[str, bytes]) -> bytes:
    """The payload of ``text`` if (and only if) its Ed25519 signature verifies under a trusted key."""
    signed = split_signed(text, prefix)
    _verify(signed, keys)
    return signed.payload


def verify_license(text: str, keys: Mapping[str, bytes]) -> LicenseClaims:
    """Verify the signature first, only then parse the claims."""
    signed = split_signed(text, LICENSE_PREFIX)
    _verify(signed, keys)
    try:
        return LicenseClaims.model_validate(parse_json(signed.payload.decode()))
    except (ValueError, ValidationError) as exc:
        raise MalformedLicenseError(f"signed payload is not valid license data: {exc}") from exc


@dataclass(frozen=True)
class RevocationList:
    issued_at: str  # ISO timestamp; a newer list replaces an older one
    revoked: frozenset[str]


def verify_revocations(text: str, keys: Mapping[str, bytes]) -> RevocationList:
    signed = split_signed(text, REVOCATION_PREFIX)
    _verify(signed, keys)
    try:
        data = parse_json(signed.payload.decode())
        return RevocationList(str(data["issued_at"]), frozenset(str(x) for x in data["revoked"]))
    except (ValueError, KeyError, TypeError) as exc:
        raise MalformedLicenseError("signed payload is not a revocation list") from exc
