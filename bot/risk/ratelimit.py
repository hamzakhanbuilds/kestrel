"""Order-rate limits and the duplicate guard (SPEC §8.3 checks 10 and 11; bug class #13).

Both are driven by the timestamps passed in (never the wall clock) so behaviour is deterministic
and testable.  A request is only *counted* when an order is actually approved.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta
from decimal import Decimal

__all__ = ["DuplicateGuard", "OrderRateLimiter"]


class OrderRateLimiter:
    """Sliding-window caps per second and per minute (the per-second cap includes the
    jurisdiction orders-per-second limit, e.g. India's retail algo threshold)."""

    def __init__(self) -> None:
        self._stamps: deque[datetime] = deque()

    def _prune(self, now: datetime) -> None:
        horizon = now - timedelta(minutes=1)
        while self._stamps and self._stamps[0] <= horizon:
            self._stamps.popleft()

    def check(self, now: datetime, per_second: int, per_minute: int, orders: int = 1) -> str | None:
        """``None`` if ``orders`` more orders fit, else the reason they do not."""
        self._prune(now)
        last_second = sum(1 for s in self._stamps if s > now - timedelta(seconds=1))
        if last_second + orders > per_second:
            return f"order rate limit: {per_second} orders per second reached"
        if len(self._stamps) + orders > per_minute:
            return f"order rate limit: {per_minute} orders per minute reached"
        return None

    def record(self, now: datetime) -> None:
        self._stamps.append(now)

    def count_last_minute(self, now: datetime) -> int:
        self._prune(now)
        return len(self._stamps)


class DuplicateGuard:
    """Rejects an identical order (instrument, side, quantity, strategy) inside the window."""

    def __init__(self) -> None:
        self._seen: dict[tuple[str, str, str, str], datetime] = {}

    @staticmethod
    def _key(
        instrument_key: str, side: str, quantity: Decimal, strategy_id: str
    ) -> tuple[str, str, str, str]:
        return (instrument_key, side, format(quantity.normalize(), "f"), strategy_id)

    def check(  # noqa: PLR0917 - mirrors record()
        self,
        instrument_key: str,
        side: str,
        quantity: Decimal,
        strategy_id: str,
        now: datetime,
        window: timedelta,
    ) -> str | None:
        seen = self._seen.get(self._key(instrument_key, side, quantity, strategy_id))
        if seen is not None and now - seen < window:
            return (
                f"duplicate order: same instrument, side, quantity and strategy approved "
                f"{now - seen} ago (window {window})"
            )
        return None

    def record(
        self, instrument_key: str, side: str, quantity: Decimal, strategy_id: str, now: datetime
    ) -> None:
        self._seen[self._key(instrument_key, side, quantity, strategy_id)] = now
        horizon = now - timedelta(hours=1)
        for key in [k for k, t in self._seen.items() if t < horizon]:
            del self._seen[key]
