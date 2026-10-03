"""Zerodha Kite Connect login and session expiry (bug class #15).

The **customer** logs in in their own browser (``login_url``), and Zerodha redirects to the app's
registered URL with a one-time ``request_token``.  The app exchanges it for an ``access_token`` via
``/session/token`` using ``sha256(api_key + request_token + api_secret)``.  We never see or store
the customer's Zerodha password and never automate their login (the broker's terms forbid it).

The access token expires at 06:00 IST the next day (a regulatory requirement), so we compute that
moment, alert early, block new orders, and leave broker-native stops alone.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, time, timedelta, timezone
from urllib.parse import urlencode

# India has no daylight saving: a fixed +05:30 offset is exact (and keeps zone data in bot.markets).
IST = timezone(timedelta(hours=5, minutes=30))
_EXPIRY_TIME = time(6, 0)
LOGIN_URL = "https://kite.zerodha.com/connect/login"


def login_url(api_key: str) -> str:
    """URL the customer opens to log in (the redirect carries ``request_token``)."""
    return f"{LOGIN_URL}?{urlencode({'v': '3', 'api_key': api_key})}"


def checksum(api_key: str, request_token: str, api_secret: str) -> str:
    return hashlib.sha256(f"{api_key}{request_token}{api_secret}".encode()).hexdigest()


def token_expiry(issued_at: datetime) -> datetime:
    """The next 06:00 IST strictly after ``issued_at`` (UTC)."""
    local = issued_at.astimezone(IST)
    expiry = datetime.combine(local.date(), _EXPIRY_TIME, tzinfo=IST)
    if expiry <= local:
        expiry += timedelta(days=1)
    return expiry.astimezone(UTC)


def parse_kite_time(text: str) -> datetime:
    """Kite timestamps are IST wall-clock strings (``YYYY-MM-DD HH:MM:SS``) or ISO with offset."""
    text = text.strip().replace(" ", "T", 1)
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=IST)
    return parsed.astimezone(UTC)
