"""IBKR historical-data pacing (bug class #16).

Limits from IBKR's TWS API documentation (read 2026-10-01): at most 60 historical requests in any
10 minutes; an identical request may not repeat within 15 seconds; 6 or more requests for the same
contract/exchange/tick type within 2 seconds is a violation; BID_ASK requests count twice.  A
violation makes IBKR stop answering for a while, so we queue and wait instead of ever violating.
Time and sleeping are injectable.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import timedelta

__all__ = ["HistoricalPacer"]


class HistoricalPacer:
    def __init__(
        self,
        *,
        max_requests: int = 60,
        window: timedelta = timedelta(minutes=10),
        identical_gap: timedelta = timedelta(seconds=15),
        same_contract_limit: int = 5,  # a 6th request within the window is a violation
        same_contract_window: timedelta = timedelta(seconds=2),
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._max = max_requests
        self._window = window.total_seconds()
        self._gap = identical_gap.total_seconds()
        self._same_n = same_contract_limit
        self._same_w = same_contract_window.total_seconds()
        self._now = monotonic
        self._sleep = sleep
        self._stamps: deque[tuple[float, int]] = deque()  # (time, cost)
        self._identical: dict[str, float] = {}
        self._per_contract: dict[str, deque[float]] = {}
        self._lock = asyncio.Lock()

    def _delay(self, request_key: str, contract_key: str, cost: int, now: float) -> float:
        waits = [0.0]
        while self._stamps and now - self._stamps[0][0] >= self._window:
            self._stamps.popleft()
        used = sum(c for _, c in self._stamps)
        if used + cost > self._max:  # wait until enough old requests age out of the window
            freed = 0
            for stamp, c in self._stamps:
                freed += c
                if used - freed + cost <= self._max:
                    waits.append(stamp + self._window - now)
                    break
        last = self._identical.get(request_key)
        if last is not None:
            waits.append(last + self._gap - now)
        recent = self._per_contract.setdefault(contract_key, deque())
        while recent and now - recent[0] >= self._same_w:
            recent.popleft()
        if len(recent) >= self._same_n:
            waits.append(recent[0] + self._same_w - now)
        return max(waits)

    async def acquire(self, request_key: str, contract_key: str, cost: int = 1) -> float:
        """Wait until the request is allowed, record it, and return the seconds waited."""
        async with self._lock:  # FIFO queue
            waited = 0.0
            while True:
                now = self._now()
                delay = self._delay(request_key, contract_key, cost, now)
                if delay <= 0:
                    break
                waited += delay
                await self._sleep(delay)
            now = self._now()
            self._stamps.append((now, cost))
            self._identical[request_key] = now
            self._per_contract.setdefault(contract_key, deque()).append(now)
            return waited
