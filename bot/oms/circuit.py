"""A per-adapter circuit breaker: too many failures in a window opens it; after a cool-off one
probe call is allowed (half-open); success closes it."""

from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta
from enum import StrEnum

__all__ = ["CircuitBreaker", "CircuitState"]


class CircuitState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    def __init__(self, failures: int, window: timedelta, cooldown: timedelta) -> None:
        self._limit, self._window, self._cooldown = failures, window, cooldown
        self._failures: deque[datetime] = deque()
        self._opened_at: datetime | None = None
        self._probing = False

    def state(self, now: datetime) -> CircuitState:
        if self._opened_at is None:
            return CircuitState.CLOSED
        if now - self._opened_at >= self._cooldown:
            return CircuitState.HALF_OPEN
        return CircuitState.OPEN

    def allow(self, now: datetime) -> bool:
        st = self.state(now)
        if st is CircuitState.CLOSED:
            return True
        if st is CircuitState.HALF_OPEN and not self._probing:
            self._probing = True  # exactly one probe at a time
            return True
        return False

    def success(self) -> None:
        self._failures.clear()
        self._opened_at = None
        self._probing = False

    def failure(self, now: datetime) -> None:
        self._probing = False
        self._failures.append(now)
        while self._failures and now - self._failures[0] > self._window:
            self._failures.popleft()
        if self._opened_at is not None or len(self._failures) >= self._limit:
            self._opened_at = now  # (re)open

    @property
    def is_open(self) -> bool:
        return self._opened_at is not None
