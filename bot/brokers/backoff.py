"""Exponential backoff with jitter (bug class #14: reconnect storms)."""

from __future__ import annotations

import random
from collections.abc import Callable, Iterator
from datetime import timedelta

__all__ = ["backoff_delays"]


def backoff_delays(
    base: timedelta = timedelta(milliseconds=500),
    cap: timedelta = timedelta(seconds=60),
    *,
    rng: Callable[[], float] = random.random,
) -> Iterator[timedelta]:
    """Endless delays: ``base * 2**n`` capped at ``cap``, scaled by jitter in [0.5, 1]."""
    attempt = 0
    while True:
        ceiling = min(cap, base * (2**attempt))
        yield ceiling * (0.5 + rng() / 2)
        attempt = min(attempt + 1, 30)
