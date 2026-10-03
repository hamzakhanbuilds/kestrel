"""TOTP (RFC 6238) verification for re-arming breakers and the kill switch.

Re-arming after a drawdown halt or a kill switch requires dashboard login plus a 2FA code (the
dashboard is Task 4; this is the verification it calls).  Codes are single-use: a code that was
already accepted is refused even inside its time window.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import struct
import threading
from datetime import UTC, datetime
from typing import Protocol

from bot.risk.keys import KeyProvider

__all__ = ["ReArmAuthorizer", "TotpVerifier", "hotp", "totp_at"]

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def hotp(key: bytes, counter: int, digits: int = 6, digest: str = "sha1") -> str:
    """RFC 4226 HOTP value for ``counter``."""
    mac = hmac.new(key, struct.pack(">Q", counter), getattr(hashlib, digest)).digest()
    offset = mac[-1] & 0x0F
    code = (int.from_bytes(mac[offset : offset + 4], "big") & 0x7FFFFFFF) % (10**digits)
    return str(code).zfill(digits)


def _counter(at: datetime, step_seconds: int) -> int:
    seconds = (at.astimezone(UTC) - _EPOCH).days * 86_400 + (at.astimezone(UTC) - _EPOCH).seconds
    return seconds // step_seconds


def totp_at(
    key: bytes, at: datetime, *, step_seconds: int = 30, digits: int = 6, digest: str = "sha1"
) -> str:
    return hotp(key, _counter(at, step_seconds), digits, digest)


class ReArmAuthorizer(Protocol):
    def verify(self, user: str, code: str, now: datetime) -> bool: ...


class TotpVerifier:
    """Verifies 6-digit TOTP codes against a secret from the OS keychain (±1 step window)."""

    def __init__(
        self, key_provider: KeyProvider, *, step_seconds: int = 30, window: int = 1, digits: int = 6
    ) -> None:
        self._keys = key_provider
        self._step = step_seconds
        self._window = window
        self._digits = digits
        self._used: dict[str, int] = {}
        self._lock = threading.Lock()

    @staticmethod
    def secret_from_base32(secret: str) -> bytes:
        cleaned = secret.replace(" ", "").upper()
        return base64.b32decode(cleaned + "=" * (-len(cleaned) % 8))

    def verify(self, user: str, code: str, now: datetime) -> bool:
        if not code.isdigit() or len(code) != self._digits:
            return False
        try:
            key = self._keys.get_key()
        except Exception:
            return False  # keychain unavailable: re-arm is refused (fail closed)
        current = _counter(now, self._step)
        with self._lock:
            for delta in range(-self._window, self._window + 1):
                counter = current + delta
                if hmac.compare_digest(hotp(key, counter, self._digits), code):
                    if self._used.get(user, -1) >= counter:
                        return False  # replayed code
                    self._used[user] = counter
                    return True
        return False
