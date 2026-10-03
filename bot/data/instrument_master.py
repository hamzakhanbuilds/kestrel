"""Daily instrument master (bug class #6: wrong lot/tick/expiry after exchange revisions).

Each broker/exchange source provides its instrument file every day; lot sizes, tick tables,
expiries, freeze quantities and price bands are read from it and never hard-coded.  Snapshots are
stored on disk (one JSON file per source per day) so a restart can trade from today's file
without re-downloading, and so the Live Preflight can tell *whether today's file is missing*.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict

from bot.core.clock import Clock, SystemClock
from bot.core.instruments import InstrumentSpec
from bot.core.types import UtcDatetime

__all__ = [
    "InstrumentMaster",
    "InstrumentSource",
    "MasterSnapshot",
    "MasterStatus",
    "RefreshResult",
]


class InstrumentSource(Protocol):
    """A broker's or exchange's instrument file (``BrokerAdapter.instrument_master`` fits)."""

    name: str

    async def fetch(self) -> list[InstrumentSpec]: ...


class MasterSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    source: str
    as_of: date  # the trading date this file was fetched for (caller's local date)
    fetched_at: UtcDatetime
    specs: list[InstrumentSpec]


@dataclass(frozen=True)
class RefreshResult:
    source: str
    ok: bool
    count: int
    detail: str


@dataclass(frozen=True)
class MasterStatus:
    ok: bool
    missing: list[str] = field(default_factory=list)  # sources with no snapshot at all
    stale: list[str] = field(default_factory=list)  # sources whose snapshot is too old
    details: list[str] = field(default_factory=list)


class InstrumentMaster:
    def __init__(
        self,
        storage_dir: Path,
        *,
        max_age: timedelta = timedelta(hours=24),
        clock: Clock | None = None,
    ) -> None:
        self._dir = storage_dir
        self._max_age = max_age
        self._clock: Clock = clock or SystemClock()
        self._snapshots: dict[str, MasterSnapshot] = {}
        self._by_key: dict[str, InstrumentSpec] = {}
        self._by_token: dict[tuple[str, str], str] = {}
        self._by_isin: dict[str, list[str]] = {}
        self._by_symbol: dict[str, list[str]] = {}

    # ------------------------------------------------------------------ refresh / persistence
    async def refresh(
        self, source: InstrumentSource, *, today: date, force: bool = False
    ) -> RefreshResult:
        """Fetch ``source`` and store it, unless a snapshot for ``today`` already exists.

        On failure the previous snapshot stays in place (and will show as stale in ``status``).
        """
        existing = self._snapshots.get(source.name) or self._read_latest(source.name)
        if not force and existing is not None and existing.as_of == today:
            self._install(existing)
            return RefreshResult(source.name, True, len(existing.specs), "already up to date")
        try:
            specs = await source.fetch()
        except Exception as exc:
            if existing is not None:
                self._install(existing)
            return RefreshResult(source.name, False, 0, f"fetch failed: {exc}")
        if not specs:
            return RefreshResult(source.name, False, 0, "source returned no instruments")
        snapshot = MasterSnapshot(
            source=source.name, as_of=today, fetched_at=self._clock.now(), specs=specs
        )
        self._write(snapshot)
        self._install(snapshot)
        return RefreshResult(source.name, True, len(specs), "refreshed")

    def load_cached(self, source_name: str) -> bool:
        """Load the most recent snapshot from disk (used at start-up).  False if none exists."""
        snapshot = self._read_latest(source_name)
        if snapshot is None:
            return False
        self._install(snapshot)
        return True

    def _path(self, source: str, day: date) -> Path:
        return self._dir / source / f"{day.isoformat()}.json"

    def _write(self, snapshot: MasterSnapshot) -> None:
        path = self._path(snapshot.source, snapshot.as_of)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(snapshot.model_dump_json())
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)  # atomic: a crash never leaves a half-written file
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def _read_latest(self, source: str) -> MasterSnapshot | None:
        folder = self._dir / source
        if not folder.is_dir():
            return None
        for path in sorted(folder.glob("*.json"), reverse=True):
            try:
                return MasterSnapshot.model_validate_json(path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                continue  # corrupt file: fall back to the previous day's snapshot
        return None

    def _install(self, snapshot: MasterSnapshot) -> None:
        self._snapshots[snapshot.source] = snapshot
        self._rebuild_indexes()

    def _rebuild_indexes(self) -> None:
        self._by_key.clear()
        self._by_token.clear()
        self._by_isin.clear()
        self._by_symbol.clear()
        for snapshot in self._snapshots.values():
            for spec in snapshot.specs:
                self._by_key[spec.key] = spec
                for source, token in spec.tokens.items():
                    self._by_token[(source, token)] = spec.key
                if spec.isin:
                    self._by_isin.setdefault(spec.isin, []).append(spec.key)
                self._by_symbol.setdefault(spec.instrument.symbol, []).append(spec.key)

    # ------------------------------------------------------------------ lookups
    def get(self, key: str) -> InstrumentSpec | None:
        return self._by_key.get(key)

    def find(self, symbol: str, exchange: str | None = None) -> list[InstrumentSpec]:
        keys = self._by_symbol.get(symbol, [])
        specs = [self._by_key[k] for k in keys]
        return [s for s in specs if exchange is None or s.instrument.exchange == exchange.upper()]

    def by_token(self, source: str, token: str) -> InstrumentSpec | None:
        key = self._by_token.get((source, token))
        return self._by_key.get(key) if key else None

    def by_isin(self, isin: str) -> list[InstrumentSpec]:
        return [self._by_key[k] for k in self._by_isin.get(isin.upper(), [])]

    def __len__(self) -> int:
        return len(self._by_key)

    # ------------------------------------------------------------------ preflight status
    def status(self, required_sources: Sequence[str], *, today: date | None = None) -> MasterStatus:
        """Is each required source's file fresh?  Missing or stale blocks trading (Task 4)."""
        now = self._clock.now()
        missing: list[str] = []
        stale: list[str] = []
        details: list[str] = []
        for name in required_sources:
            snapshot = self._snapshots.get(name)
            if snapshot is None:
                missing.append(name)
                details.append(f"{name}: no instrument file loaded")
                continue
            age = now - snapshot.fetched_at
            if age > self._max_age or (today is not None and snapshot.as_of != today):
                stale.append(name)
                details.append(
                    f"{name}: file is from {snapshot.as_of} (fetched {age} ago); "
                    "today's file is missing"
                )
        return MasterStatus(not missing and not stale, missing, stale, details)
