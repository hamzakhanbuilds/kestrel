"""Async token-bucket rate limiting, one bucket per adapter per endpoint (bug class #13).

Limits come from each broker's documentation (see ``docs/brokers/*.md``) and are set a little
below the published ceiling so that a burst never reaches the broker's own limiter (a ban).
Time and sleeping are injectable so tests run instantly and deterministically.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal

__all__ = ["RateLimiter", "RateSpec", "TokenBucket"]


@dataclass(frozen=True)
class RateSpec:
    """``capacity`` requests may burst; the bucket refills at ``per_second`` tokens/second."""

    per_second: Decimal
    capacity: int = 1

    def __post_init__(self) -> None:
        if self.per_second <= 0 or self.capacity < 1:
            raise ValueError("rate must be positive and capacity at least 1")


class TokenBucket:
    def __init__(
        self,
        spec: RateSpec,
        *,
        monotonic_ns: Callable[[], int] = time.monotonic_ns,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._spec = spec
        self._now = monotonic_ns
        self._sleep = sleep
        self._tokens = Decimal(spec.capacity)
        self._stamp = monotonic_ns()
        self._lock = asyncio.Lock()

    def _refill(self) -> None:
        now = self._now()
        elapsed = Decimal(now - self._stamp) / Decimal(1_000_000_000)
        self._stamp = now
        self._tokens = min(
            Decimal(self._spec.capacity), self._tokens + elapsed * self._spec.per_second
        )

    async def acquire(self, cost: int = 1) -> Decimal:
        """Wait until ``cost`` tokens are available; returns the seconds waited."""
        if cost > self._spec.capacity:
            raise ValueError("cost exceeds bucket capacity")
        waited = Decimal(0)
        async with self._lock:  # FIFO: waiters queue on the lock
            while True:
                self._refill()
                if self._tokens >= cost:
                    self._tokens -= cost
                    return waited
                missing = Decimal(cost) - self._tokens
                delay = missing / self._spec.per_second
                waited += delay
                await self._sleep(float(delay))  # asyncio.sleep takes seconds; not money

    def penalize(self, seconds: Decimal) -> None:
        """After a 429: drain the bucket for ``seconds`` so callers back off."""
        self._tokens = -self._spec.per_second * seconds


class RateLimiter:
    """A set of named buckets (``orders``, ``quotes``, ``default`` ...)."""

    def __init__(
        self,
        specs: Mapping[str, RateSpec],
        *,
        monotonic_ns: Callable[[], int] = time.monotonic_ns,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if "default" not in specs:
            raise ValueError("a 'default' bucket is required")
        self._buckets = {
            n: TokenBucket(s, monotonic_ns=monotonic_ns, sleep=sleep) for n, s in specs.items()
        }

    async def acquire(self, endpoint: str = "default", cost: int = 1) -> Decimal:
        return await self._buckets.get(endpoint, self._buckets["default"]).acquire(cost)

    def penalize(self, endpoint: str, seconds: Decimal) -> None:
        self._buckets.get(endpoint, self._buckets["default"]).penalize(seconds)
