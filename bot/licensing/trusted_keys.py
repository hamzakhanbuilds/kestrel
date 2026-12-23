"""The seller's public key(s) this build trusts.

Release builds ship ``public_keys.json`` next to this file: ``{"<key id>": "<base64 raw Ed25519 public key>"}``.  For testing and
for self-hosted sellers, ``BOT_LICENSE_PUBLIC_KEYS`` may carry the same JSON.  With neither, **no key is trusted**: every license
fails verification, so every LIVE entry is frozen (paper trading still works).  Only public keys ever live here; the private key
stays with the seller (``tools/seller``).
"""

from __future__ import annotations

import base64
import json
import os
from collections.abc import Mapping
from pathlib import Path

from bot.licensing.errors import LicenseError

__all__ = ["load_trusted_keys"]

PACKAGED = Path(__file__).with_name("public_keys.json")


def _decode(value: str) -> bytes:
    """Standard base64, or the unpadded URL-safe form that ``licensectl keygen`` writes to ``public_key.b64``."""
    text = value.strip().replace("-", "+").replace("_", "/")
    return base64.b64decode(text + "=" * (-len(text) % 4), validate=True)


def _parse(text: str, source: str) -> dict[str, bytes]:
    try:
        raw = json.loads(text)
        if not isinstance(raw, dict):
            raise TypeError("must be an object")
        keys = {str(k): _decode(str(v)) for k, v in raw.items()}
    except (ValueError, TypeError) as exc:
        raise LicenseError(f"{source} is not a valid public key map: {exc}") from exc
    for key_id, key in keys.items():
        if len(key) != 32:
            raise LicenseError(f"{source}: key {key_id!r} is not a 32-byte Ed25519 public key")
    return keys


def load_trusted_keys(
    env: Mapping[str, str] | None = None, packaged: Path | None = None
) -> dict[str, bytes]:
    """Packaged keys plus any in ``BOT_LICENSE_PUBLIC_KEYS`` (the environment can add keys, never replace the packaged ones)."""
    environ = os.environ if env is None else env
    keys: dict[str, bytes] = {}
    path = packaged or PACKAGED
    if path.exists():
        keys.update(_parse(path.read_text(encoding="utf-8"), str(path)))
    extra = environ.get("BOT_LICENSE_PUBLIC_KEYS")
    if extra:
        for key_id, key in _parse(extra, "BOT_LICENSE_PUBLIC_KEYS").items():
            keys.setdefault(key_id, key)
    return keys
