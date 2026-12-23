"""Access to the HMAC keys that sign risk limits and approval tokens.

Keys live in the OS keychain (``keyring``).  Two protections keep the AI layer and the learning
loop away from them (SPEC §8.1, TASK 2 rule 6):

1. **Module boundary** - ``bot.ai`` and ``bot.learning`` may only import the read-only risk view
   (enforced by ``tests/risk/test_isolation.py``).
2. **Runtime caller guard** - :func:`assert_trusted_caller` walks the call stack and raises
   :class:`ForbiddenCallerError` if any frame belongs to one of those packages, so even an indirect
   call path cannot obtain a key or write the limits file.
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import sys
from pathlib import Path
from typing import Protocol

import keyring
from keyring.errors import KeyringError

from bot.risk.errors import ForbiddenCallerError, KeyUnavailableError

__all__ = [
    "FORBIDDEN_PACKAGES",
    "FileKeyProvider",
    "KeyProvider",
    "KeyringKeyProvider",
    "StaticKeyProvider",
    "assert_trusted_caller",
    "key_fingerprint",
]

FORBIDDEN_PACKAGES = ("bot.ai", "bot.learning")
_MIN_KEY_BYTES = 32


def assert_trusted_caller() -> None:
    """Raise if any caller on the stack lives in ``bot.ai`` or ``bot.learning``."""
    frame = sys._getframe(1)
    while frame is not None:
        module = frame.f_globals.get("__name__", "")
        if isinstance(module, str) and any(
            module == pkg or module.startswith(pkg + ".") for pkg in FORBIDDEN_PACKAGES
        ):
            raise ForbiddenCallerError(
                f"{module} may not access risk signing keys or write risk limits"
            )
        frame = frame.f_back  # type: ignore[assignment]


def key_fingerprint(key: bytes) -> str:
    """Short, non-reversible identifier of a key (safe to log and to put in tokens)."""
    return hashlib.sha256(b"key-id:" + key).hexdigest()[:16]


class KeyProvider(Protocol):
    def get_key(self) -> bytes: ...


class KeyringKeyProvider:
    """A 256-bit key stored base64-encoded in the OS keychain under ``(service, name)``."""

    def __init__(
        self,
        service: str,
        name: str,
        *,
        create_if_missing: bool = False,
        min_bytes: int = _MIN_KEY_BYTES,
    ) -> None:
        self._service = service
        self._name = name
        self._create = create_if_missing
        self._min_bytes = min_bytes

    def get_key(self) -> bytes:
        assert_trusted_caller()
        try:
            stored = keyring.get_password(self._service, self._name)
            if stored is None and self._create:
                stored = base64.b64encode(secrets.token_bytes(_MIN_KEY_BYTES)).decode()
                keyring.set_password(self._service, self._name, stored)
        except KeyringError as exc:
            raise KeyUnavailableError(f"OS keychain unavailable: {exc}") from exc
        except Exception as exc:  # any backend failure: fail closed
            raise KeyUnavailableError(f"OS keychain error: {type(exc).__name__}") from exc
        if not stored:
            raise KeyUnavailableError(
                f"no key '{self._name}' in keychain service '{self._service}'"
            )
        try:
            key = base64.b64decode(stored, validate=True)
        except ValueError as exc:
            raise KeyUnavailableError("keychain entry is not valid base64") from exc
        if len(key) < self._min_bytes:
            raise KeyUnavailableError(f"keychain key is shorter than {self._min_bytes * 8} bits")
        return key


class FileKeyProvider:
    """A 256-bit key in an owner-only file (containers and headless servers: no OS keychain).

    The file holds the key base64-encoded.  It is created with mode 0600 from the first byte
    (``O_EXCL``), and a key file that group or others can read is refused: a key anyone could
    have copied is not a key.  The directory should be a volume only the bot's user can enter.
    """

    def __init__(
        self, path: Path | str, *, create_if_missing: bool = False, min_bytes: int = _MIN_KEY_BYTES
    ) -> None:
        self._path = Path(path)
        self._create = create_if_missing
        self._min_bytes = min_bytes

    def get_key(self) -> bytes:
        assert_trusted_caller()
        try:
            if not self._path.exists() and self._create:
                self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as handle:
                    handle.write(base64.b64encode(secrets.token_bytes(_MIN_KEY_BYTES)).decode())
            mode = self._path.stat().st_mode
            if mode & 0o077 and sys.platform != "win32":  # Windows reports no real modes
                raise KeyUnavailableError(
                    f"{self._path.name} is readable by other users "
                    f"(mode {mode & 0o777:o}): refusing to use it"
                )
            stored = self._path.read_text(encoding="utf-8").strip()
        except KeyUnavailableError:
            raise
        except FileNotFoundError as exc:
            raise KeyUnavailableError(f"no key file {self._path.name}") from exc
        except OSError as exc:
            raise KeyUnavailableError(f"cannot read the key file: {type(exc).__name__}") from exc
        try:
            key = base64.b64decode(stored, validate=True)
        except ValueError as exc:
            raise KeyUnavailableError("the key file is not valid base64") from exc
        if len(key) < self._min_bytes:
            raise KeyUnavailableError(f"the key file holds fewer than {self._min_bytes * 8} bits")
        return key


class StaticKeyProvider:
    """An injected key (tests, or a key handed over by a secure launcher)."""

    def __init__(self, key: bytes, *, min_bytes: int = _MIN_KEY_BYTES) -> None:
        if len(key) < min_bytes:
            raise ValueError(f"keys must be at least {min_bytes * 8} bits")
        self._key = key

    def get_key(self) -> bytes:
        assert_trusted_caller()
        return self._key
