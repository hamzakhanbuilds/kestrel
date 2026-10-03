"""Per-instrument locks: two strategies (or a fill and an exit) cannot race on one instrument
(bug class #24)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

__all__ = ["InstrumentLocks"]


class InstrumentLocks:
    def __init__(self) -> None:
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}

    def lock(self, adapter: str, instrument_key: str) -> asyncio.Lock:
        return self._locks.setdefault((adapter, instrument_key), asyncio.Lock())

    @asynccontextmanager
    async def hold(self, adapter: str, instrument_key: str) -> AsyncIterator[None]:
        async with self.lock(adapter, instrument_key):
            yield
