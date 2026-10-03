"""Identifier generation.

Client order IDs are ``<mode prefix><ULID>`` (for example ``L-01J8...``): 28 characters, time
sortable, globally unique and namespaced by mode so a paper order can never be mistaken for a
live one (bug class #28).  28 characters fits every broker tag/reference length we support.
"""

from __future__ import annotations

import secrets
import time

from bot.core.enums import Mode

__all__ = ["mode_from_client_order_id", "new_client_order_id", "new_ulid"]

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_ULID_LEN = 26


def new_ulid(timestamp_ms: int | None = None, randomness: bytes | None = None) -> str:
    """Generate a 26-character ULID.  ``timestamp_ms``/``randomness`` are injectable for tests."""
    ts = time.time_ns() // 1_000_000 if timestamp_ms is None else timestamp_ms
    if not 0 <= ts < (1 << 48):
        raise ValueError("timestamp out of ULID range")
    rand = secrets.token_bytes(10) if randomness is None else randomness
    if len(rand) != 10:
        raise ValueError("randomness must be exactly 10 bytes")
    value = (ts << 80) | int.from_bytes(rand, "big")
    chars = []
    for _ in range(_ULID_LEN):
        chars.append(_CROCKFORD[value & 0x1F])
        value >>= 5
    return "".join(reversed(chars))


def new_client_order_id(mode: Mode, *, timestamp_ms: int | None = None) -> str:
    """Create a fresh client order ID namespaced for ``mode``."""
    return f"{mode.id_prefix}{new_ulid(timestamp_ms)}"


def mode_from_client_order_id(client_order_id: str) -> Mode | None:
    """Return the mode encoded in an ID's prefix, or ``None`` if it has no known prefix."""
    for mode in Mode:
        if client_order_id.startswith(mode.id_prefix):
            return mode
    return None
