"""Broker timestamps: a time without a zone is refused, never read as the machine's local time.

``datetime.astimezone`` on a naive value silently assumes the *computer's* time zone, so the same
broker reply would mean different instants on a laptop in Mumbai and on a server in UTC.  Every
adapter that parses an ISO timestamp from a broker goes through here.
"""

from __future__ import annotations

from datetime import UTC, datetime

__all__ = ["utc_from"]


def utc_from(value: datetime, *, what: str = "timestamp") -> datetime:
    """``value`` as UTC; raises ``ValueError`` if it carries no zone."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"broker {what} {value.isoformat()!r} has no time zone")
    return value.astimezone(UTC)
