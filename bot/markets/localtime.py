"""Exchange-local wall-clock time to UTC (bug class #5: only this package converts)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

__all__ = ["day_and_time_left", "local_to_utc"]


def local_to_utc(naive: datetime, zone: str) -> datetime:
    """``naive`` is wall-clock time in the IANA zone ``zone`` (a vendor's stamps); returns UTC."""
    if naive.tzinfo is not None:
        raise ValueError("local_to_utc takes a naive datetime")
    return naive.replace(tzinfo=ZoneInfo(zone)).astimezone(UTC)


def day_and_time_left(at: datetime, zone: str) -> tuple[date, timedelta]:
    """The calendar day of ``at`` in ``zone``, and how long until that day ends there."""
    now = at.astimezone(ZoneInfo(zone))
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return now.date(), midnight - now
