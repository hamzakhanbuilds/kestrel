"""Secrets handling (SPEC §14).

* :class:`Secret` wraps a sensitive string and refuses to print it: ``str``, ``repr``, f-strings,
  ``model_dump`` and JSON all show a mask.  The only way out is the explicit ``reveal()``.
* Secrets are loaded from the environment, the OS keychain (``keyring``) or Docker secrets -
  never from config files, code or the journal.
* Every value a provider hands out is registered with the redactor so the logging layer (and
  the AI prompt builder, later) can scrub it even when it appears inside a larger string.
"""

from __future__ import annotations

import hmac
import os
import re
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

import keyring
from keyring.errors import KeyringError
from pydantic import GetCoreSchemaHandler, GetJsonSchemaHandler
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import core_schema

__all__ = [
    "MASK",
    "ChainSecrets",
    "DockerSecrets",
    "EnvSecrets",
    "KeyringSecrets",
    "MissingSecretError",
    "Secret",
    "SecretsProvider",
    "is_sensitive_key",
    "redact_secret_patterns",
    "redact_text",
    "redact_value",
    "register_secret_value",
]

MASK = "**********"
_MIN_REGISTERED_LENGTH = 6  # shorter values would mask ordinary words; documented limitation

_SENSITIVE_KEY = re.compile(
    r"(^|[_\-.])(password|passwd|secret|token|apikey|api[_\-]?key|private[_\-]?key|"
    r"access[_\-]?key|authorization|auth|cookie|credential|credentials|signature|totp|otp)$",
    re.IGNORECASE,
)

_registry_lock = threading.Lock()
_registered_values: set[str] = set()


def is_sensitive_key(key: str) -> bool:
    """Whether a mapping key looks like it holds a secret (``api_key``, ``db_password`` ...)."""
    return bool(_SENSITIVE_KEY.search(key))


def register_secret_value(value: str) -> None:
    """Remember ``value`` so :func:`redact_text` can scrub it anywhere it appears."""
    if len(value) >= _MIN_REGISTERED_LENGTH:
        with _registry_lock:
            _registered_values.add(value)


def redact_text(text: str) -> str:
    """Replace every registered secret value occurring in ``text`` with the mask."""
    with _registry_lock:
        values = sorted(_registered_values, key=len, reverse=True)
    for value in values:
        if value in text:
            text = text.replace(value, MASK)
    return text


_SECRET_PATTERNS = (
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"),
    re.compile(r"\b\d{8,10}:[A-Za-z0-9_\-]{35}\b"),  # Telegram bot token
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),  # AWS access key id
    re.compile(r"(?i)\b(?:api[_-]?key|secret|password|passphrase|token)\b\s*[:=]\s*\S{6,}"),
)


def redact_secret_patterns(text: str) -> str:
    """Mask anything that looks like a credential, registered or not (outbound text, exports)."""
    text = redact_text(text)
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(MASK, text)
    return text


def redact_value(value: Any, *, _key: str | None = None) -> Any:  # noqa: PLR0911
    """Deeply redact ``value``: Secrets, sensitive keys and registered secret substrings."""
    if isinstance(value, Secret):
        return MASK
    if _key is not None and is_sensitive_key(_key) and value not in (None, "", False):
        return MASK
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return {k: redact_value(v, _key=str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_value(v) for v in value]
    if isinstance(value, tuple):
        return tuple(redact_value(v) for v in value)
    if isinstance(value, set | frozenset):
        return [redact_value(v) for v in value]
    return value


class Secret:
    """A string that never reveals itself by accident."""

    __slots__ = ("_value",)

    def __init__(self, value: str | Secret) -> None:
        raw = value.reveal() if isinstance(value, Secret) else value
        if not isinstance(raw, str):
            raise TypeError("Secret requires a str")
        object.__setattr__(self, "_value", raw)
        register_secret_value(raw)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("Secret is immutable")

    def reveal(self) -> str:
        """Return the raw value.  Call this only at the point of use (an HTTP header, a DSN)."""
        value: str = object.__getattribute__(self, "_value")
        return value

    def __bool__(self) -> bool:
        return bool(self.reveal())

    def __len__(self) -> int:
        return len(self.reveal())

    def __str__(self) -> str:
        return MASK

    def __repr__(self) -> str:
        return f"Secret('{MASK}')"

    def __format__(self, format_spec: str) -> str:
        return MASK

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Secret):
            return hmac.compare_digest(self.reveal().encode(), other.reveal().encode())
        return NotImplemented

    def __hash__(self) -> int:
        return hash(Secret)  # constant: hashing must not leak information about the value

    def __copy__(self) -> Secret:
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> Secret:
        return self

    def __reduce__(self) -> Any:
        raise TypeError("Secret cannot be pickled")

    # --- pydantic integration: accepts str/Secret, always serialises masked
    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        def validate(value: Any) -> Secret:
            if isinstance(value, Secret):
                return value
            if isinstance(value, str):
                return Secret(value)
            raise ValueError("secret must be a string")

        return core_schema.no_info_plain_validator_function(
            validate,
            serialization=core_schema.plain_serializer_function_ser_schema(
                lambda _v: MASK, return_schema=core_schema.str_schema()
            ),
        )

    @classmethod
    def __get_pydantic_json_schema__(
        cls, _core_schema: core_schema.CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        return {"type": "string", "format": "password", "writeOnly": True}


class MissingSecretError(LookupError):
    """A required secret is not configured.  The message never contains secret material."""


class SecretsProvider(Protocol):
    name: str

    def get(self, name: str) -> Secret | None: ...


def _normalize(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", name).upper()


class EnvSecrets:
    """Reads ``BOT_SECRET_<NAME>`` environment variables."""

    name = "env"

    def __init__(self, env: Mapping[str, str] | None = None, prefix: str = "BOT_SECRET_") -> None:
        self._env = os.environ if env is None else env
        self._prefix = prefix

    def get(self, name: str) -> Secret | None:
        value = self._env.get(self._prefix + _normalize(name))
        return Secret(value) if value else None


class DockerSecrets:
    """Reads Docker/Compose secrets mounted as files (``/run/secrets/<name>``)."""

    name = "docker"

    def __init__(self, directory: Path | str = "/run/secrets") -> None:
        self._dir = Path(directory)

    def get(self, name: str) -> Secret | None:
        path = self._dir / name.lower()
        try:
            if path.is_file():
                value = path.read_text(encoding="utf-8").strip()
                return Secret(value) if value else None
        except OSError:
            return None
        return None


class KeyringSecrets:
    """Reads secrets from the OS keychain (macOS Keychain, Windows Credential Locker, ...)."""

    name = "keyring"

    def __init__(self, service: str = "trading-bot") -> None:
        self._service = service

    def get(self, name: str) -> Secret | None:
        try:
            value = keyring.get_password(self._service, name)
        except KeyringError:  # headless box with no usable backend
            return None
        return Secret(value) if value else None

    def set(self, name: str, value: str) -> None:
        keyring.set_password(self._service, name, value)


class ChainSecrets:
    """Try providers in order; the first hit wins."""

    name = "chain"

    def __init__(self, providers: Sequence[SecretsProvider]) -> None:
        self._providers = list(providers)

    def get(self, name: str) -> Secret | None:
        for provider in self._providers:
            secret = provider.get(name)
            if secret is not None:
                return secret
        return None

    def require(self, name: str) -> Secret:
        secret = self.get(name)
        if secret is None:
            tried = ", ".join(p.name for p in self._providers) or "no providers"
            raise MissingSecretError(
                f"secret {name!r} is not configured (looked in: {tried}). "
                f"Set env var BOT_SECRET_{_normalize(name)} or store it in the OS keychain."
            )
        return secret
