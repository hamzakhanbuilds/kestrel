"""Exchange-local wall-clock time to UTC (bug class #5: only this package converts)."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

__all__ = ["local_to_utc"]


def local_to_utc(naive: datetime, zone: str) -> datetime:
    """``naive`` is wall-clock time in the IANA zone ``zone`` (a vendor's stamps); returns UTC."""
    if naive.tzinfo is not None:
        raise ValueError("local_to_utc takes a naive datetime")
    return naive.replace(tzinfo=ZoneInfo(zone)).astimezone(UTC)
