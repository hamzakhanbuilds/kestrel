"""Persistence for the learning loop: the journal's component-state table under the ``learning.`` prefix.

Every change is also appended to the journal's audit trail by ``Journal.put_state``.  This store cannot reach the Risk Engine's
keys (``risk.*``): the prefix is fixed, and a key that tries to leave it is refused.
"""

from __future__ import annotations

from typing import Any

from bot.core.journal import Journal

__all__ = ["LearningStore"]

PREFIX = "learning."


class LearningStore:
    def __init__(self, journal: Journal) -> None:
        self._journal = journal

    @staticmethod
    def _key(key: str) -> str:
        if not key or ".." in key or key.startswith(("/", ".")) or ":" in key:
            raise ValueError(f"invalid learning key {key!r}")
        return PREFIX + key

    def get(self, key: str) -> dict[str, Any] | None:
        found = self._journal.get_state(self._key(key))
        return found[0] if found is not None else None

    def put(self, key: str, value: dict[str, Any]) -> None:
        self._journal.put_state(self._key(key), value)
