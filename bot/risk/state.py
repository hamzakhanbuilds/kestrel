"""Persistence for risk state that must survive restarts (breakers, kill switch, ramp-up, flags).

A restart must never reset a halt.  ``JournalStateStore`` keeps the latest value in the journal's
``kv_state`` table and appends every change to the audit trail in the same transaction.
"""

from __future__ import annotations

import copy
import threading
from typing import Any, Protocol

from bot.core.journal import Journal
from bot.risk.errors import StateError

__all__ = ["JournalStateStore", "MemoryStateStore", "StateStore"]


class StateStore(Protocol):
    def load(self, key: str) -> dict[str, Any] | None: ...

    def save(self, key: str, value: dict[str, Any]) -> None: ...


class MemoryStateStore:
    """In-process store (tests/backtests).  ``fail_writes`` simulates a broken database."""

    def __init__(self) -> None:
        self._data: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self.fail_writes = False

    def load(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            value = self._data.get(key)
            return copy.deepcopy(value) if value is not None else None

    def save(self, key: str, value: dict[str, Any]) -> None:
        if self.fail_writes:
            raise StateError(f"cannot persist risk state '{key}'")
        with self._lock:
            self._data[key] = copy.deepcopy(value)


class JournalStateStore:
    def __init__(self, journal: Journal, prefix: str = "risk.") -> None:
        self._journal = journal
        self._prefix = prefix

    def load(self, key: str) -> dict[str, Any] | None:
        try:
            found = self._journal.get_state(self._prefix + key)
        except Exception as exc:
            raise StateError(f"cannot read risk state '{key}': {exc}") from exc
        return found[0] if found is not None else None

    def save(self, key: str, value: dict[str, Any]) -> None:
        try:
            self._journal.put_state(self._prefix + key, value)
        except Exception as exc:
            raise StateError(f"cannot persist risk state '{key}': {exc}") from exc
