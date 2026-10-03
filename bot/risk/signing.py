"""Signed risk-limits and seller-ceilings files (SPEC §8.1).

``risk_limits.yaml`` is accompanied by ``risk_limits.yaml.sig``: a small JSON document holding an
HMAC-SHA256 of the exact file bytes, keyed with a secret held in the OS keychain.  On every use the
Risk Engine re-reads both files; if either changed, the signature, schema and seller ceilings are
checked again, and *any* failure makes the engine refuse to approve anything.  There is no fallback
to a previously good copy: a tampered or corrupted file must stop trading, not be ignored.

Only trusted callers may sign (see ``keys.assert_trusted_caller``): the dashboard's save action
(Task 4) and the CLI.  The AI layer and the learning loop cannot.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

import yaml

from bot.core.dataio import parse_yaml
from bot.risk.ceilings import SellerCeilings, ceiling_violations, effective_limits
from bot.risk.errors import CeilingViolationError, LimitsError, LimitsIntegrityError
from bot.risk.keys import KeyProvider, assert_trusted_caller, key_fingerprint
from bot.risk.limits import RiskLimits, limits_from_mapping

__all__ = [
    "SIGNATURE_SUFFIX",
    "LimitsSnapshot",
    "SignedLimitsSource",
    "load_signed_ceilings",
    "read_verified",
    "sign_file",
    "write_signed_ceilings",
    "write_signed_limits",
]

SIGNATURE_SUFFIX = ".sig"
_DOMAIN = b"bot-risk-file-v1\n"  # domain separation: a file MAC can never be a token MAC


def _sig_path(path: Path) -> Path:
    return path.with_name(path.name + SIGNATURE_SUFFIX)


def _mac(key: bytes, data: bytes) -> str:
    return hmac.new(key, _DOMAIN + data, hashlib.sha256).hexdigest()


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def sign_file(path: Path, key_provider: KeyProvider) -> Path:
    """Write ``<path>.sig`` for the current bytes of ``path``.  Trusted callers only."""
    assert_trusted_caller()
    data = path.read_bytes()
    key = key_provider.get_key()
    signature = {
        "version": 1,
        "alg": "HMAC-SHA256",
        "key_id": key_fingerprint(key),
        "sha256": hashlib.sha256(data).hexdigest(),
        "mac": _mac(key, data),
    }
    target = _sig_path(path)
    _atomic_write(target, json.dumps(signature, sort_keys=True).encode())
    return target


def read_verified(path: Path, key_provider: KeyProvider) -> bytes:
    """Return the bytes of ``path`` if and only if its signature verifies."""
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise LimitsIntegrityError(f"cannot read {path.name}: {exc}") from exc
    sig_file = _sig_path(path)
    try:
        signature = json.loads(sig_file.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise LimitsIntegrityError(f"signature file {sig_file.name} is missing") from exc
    except (OSError, ValueError) as exc:
        raise LimitsIntegrityError(f"signature file {sig_file.name} is unreadable") from exc
    if not isinstance(signature, dict) or signature.get("alg") != "HMAC-SHA256":
        raise LimitsIntegrityError("unsupported or malformed signature")
    mac = signature.get("mac")
    if not isinstance(mac, str):
        raise LimitsIntegrityError("signature has no MAC")
    key = key_provider.get_key()
    if not hmac.compare_digest(mac, _mac(key, data)):
        raise LimitsIntegrityError(
            f"{path.name} does not match its signature (edited outside the dashboard, "
            "corrupted, or signed with another key); trading is blocked until it is re-signed"
        )
    return data


def _dump_yaml(payload: dict[str, object]) -> bytes:
    return yaml.safe_dump(payload, sort_keys=True, allow_unicode=True).encode()


def write_signed_limits(
    limits: RiskLimits, path: Path, key_provider: KeyProvider, ceilings: SellerCeilings
) -> None:
    """Save customer limits and sign them.  Refuses limits above the seller ceilings."""
    assert_trusted_caller()
    problems = ceiling_violations(limits, ceilings)
    if problems:
        raise CeilingViolationError("; ".join(problems))
    _atomic_write(path, _dump_yaml(limits.model_dump(mode="json")))
    sign_file(path, key_provider)


def write_signed_ceilings(ceilings: SellerCeilings, path: Path, key_provider: KeyProvider) -> None:
    """Seller tooling: write and sign a ceilings file (Task 5 embeds these in the license)."""
    assert_trusted_caller()
    _atomic_write(path, _dump_yaml(ceilings.model_dump(mode="json")))
    sign_file(path, key_provider)


def load_signed_ceilings(path: Path, key_provider: KeyProvider) -> SellerCeilings:
    data = read_verified(path, key_provider)
    try:
        return SellerCeilings.model_validate(parse_yaml(data.decode("utf-8")))
    except (ValueError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise LimitsError(f"invalid seller ceilings file: {exc}") from exc


@dataclass(frozen=True)
class LimitsSnapshot:
    """The limits in force: as written by the customer, and after applying seller ceilings."""

    customer: RiskLimits
    effective: RiskLimits
    ceilings: SellerCeilings
    content_sha256: str


class SignedLimitsSource:
    """Serves the verified, ceiling-bounded limits; re-verifies whenever the files change."""

    def __init__(self, path: Path, key_provider: KeyProvider, ceilings: SellerCeilings) -> None:
        self._path = path
        self._keys = key_provider
        self._ceilings = ceilings
        self._cache_key: tuple[bytes, bytes] | None = None
        self._cached: LimitsSnapshot | None = None

    @property
    def path(self) -> Path:
        return self._path

    def current(self) -> LimitsSnapshot:
        """Verified limits, or an exception (``LimitsError`` / ``KeyUnavailableError``)."""
        try:
            fingerprint = (
                hashlib.sha256(self._path.read_bytes()).digest(),
                hashlib.sha256(_sig_path(self._path).read_bytes()).digest(),
            )
        except OSError as exc:
            self._cached, self._cache_key = None, None
            raise LimitsIntegrityError(f"risk limits or signature unreadable: {exc}") from exc
        if self._cached is not None and fingerprint == self._cache_key:
            return self._cached
        self._cached, self._cache_key = None, None  # never fall back to an older good copy
        data = read_verified(self._path, self._keys)
        try:
            customer = limits_from_mapping(parse_yaml(data.decode("utf-8")) or {})
        except (ValueError, UnicodeDecodeError, yaml.YAMLError) as exc:
            raise LimitsError(f"risk limits file is invalid: {exc}") from exc
        effective = effective_limits(customer, self._ceilings)
        snapshot = LimitsSnapshot(customer, effective, self._ceilings, fingerprint[0].hex())
        self._cached, self._cache_key = snapshot, fingerprint
        return snapshot
