"""Clocks and the NTP drift check (bug class #25).

``Clock`` is injected wherever "now" matters so tests and backtests control time.  The drift
check is a minimal SNTP client (RFC 4330) using integer nanosecond arithmetic only.
"""

from __future__ import annotations

import socket
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Protocol

__all__ = [
    "Clock",
    "ClockCheck",
    "FixedClock",
    "NtpTransport",
    "SystemClock",
    "check_clock",
    "measure_drift_ms",
]

_NTP_UNIX_OFFSET_S = 2_208_988_800  # seconds between 1900-01-01 and 1970-01-01
_NS = 1_000_000_000


class Clock(Protocol):
    def now(self) -> datetime:
        """Current time as a timezone-aware UTC datetime."""
        ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class FixedClock:
    """A controllable clock for tests and backtests."""

    def __init__(self, start: datetime) -> None:
        if start.tzinfo is None:
            raise ValueError("FixedClock requires an aware datetime")
        self._now = start.astimezone(UTC)

    def now(self) -> datetime:
        return self._now

    def set(self, value: datetime) -> None:
        if value.tzinfo is None:
            raise ValueError("FixedClock requires an aware datetime")
        self._now = value.astimezone(UTC)

    def advance(self, delta: timedelta) -> None:
        self._now += delta


class NtpTransport(Protocol):
    def __call__(self, server: str, timeout_s: int) -> tuple[int, bytes, int]:
        """Send an SNTP request and return ``(t1_ns, response_packet, t4_ns)``.

        ``t1_ns``/``t4_ns`` are the local send/receive instants in Unix nanoseconds.
        """
        ...


def _udp_transport(server: str, timeout_s: int) -> tuple[int, bytes, int]:
    packet = bytearray(48)
    packet[0] = 0x1B  # LI=0, VN=3, Mode=3 (client)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout_s)
        t1 = time.time_ns()
        sock.sendto(bytes(packet), (server, 123))
        data, _ = sock.recvfrom(512)
        t4 = time.time_ns()
    return t1, data, t4


def _ntp_ts_to_unix_ns(data: bytes, offset: int) -> int:
    seconds = int.from_bytes(data[offset : offset + 4], "big")
    fraction = int.from_bytes(data[offset + 4 : offset + 8], "big")
    return (seconds - _NTP_UNIX_OFFSET_S) * _NS + ((fraction * _NS) >> 32)


def measure_drift_ms(
    server: str, *, timeout_s: int = 3, transport: NtpTransport | None = None
) -> Decimal:
    """Clock offset against ``server`` in milliseconds (positive = local clock is *behind*)."""
    send = transport or _udp_transport
    t1, data, t4 = send(server, timeout_s)
    if len(data) < 48:
        raise ValueError("short NTP response")
    t2 = _ntp_ts_to_unix_ns(data, 32)  # server receive time
    t3 = _ntp_ts_to_unix_ns(data, 40)  # server transmit time
    offset_ns = ((t2 - t1) + (t3 - t4)) // 2
    return Decimal(offset_ns) / Decimal(1_000_000)


@dataclass(frozen=True)
class ClockCheck:
    ok: bool
    drift_ms: Decimal | None
    server: str | None
    max_drift_ms: Decimal
    detail: str


def check_clock(
    servers: Sequence[str],
    max_drift_ms: Decimal = Decimal(500),
    *,
    timeout_s: int = 3,
    transport: NtpTransport | None = None,
    measure: Callable[..., Decimal] = measure_drift_ms,
) -> ClockCheck:
    """Try each server in turn; fail closed if none can be reached or drift is too large."""
    errors: list[str] = []
    for server in servers:
        try:
            drift = measure(server, timeout_s=timeout_s, transport=transport)
        except (OSError, ValueError) as exc:
            errors.append(f"{server}: {exc}")
            continue
        ok = abs(drift) <= max_drift_ms
        detail = (
            f"drift {drift:.1f} ms vs {server}"
            if ok
            else f"clock drift {drift:.1f} ms exceeds limit {max_drift_ms} ms (server {server})"
        )
        return ClockCheck(ok, drift, server, max_drift_ms, detail)
    return ClockCheck(
        False, None, None, max_drift_ms, "no NTP server reachable: " + "; ".join(errors)
    )
