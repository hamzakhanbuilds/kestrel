"""Immutable strategy versions with one-click rollback (TASK 4 C.6).

A *version* is a strategy's parameter set, frozen at registration: it can be read and made live, never edited.  Registering the same
parameters again returns the existing version.  The registry keeps, per strategy, which version is live and the history of live
changes, so :meth:`VersionRegistry.rollback` can return to the last version that was live and was **not** later marked bad, with
exactly the parameters it had.

The ``tag`` of a version is what the live runner passes as the strategy version of every signal, so the Risk Engine's ramp-up
(50 % risk for 10 days after a version change) triggers by itself when a new version goes live.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from bot.learning.store import LearningStore

__all__ = ["LiveChange", "StrategyVersion", "VersionError", "VersionRegistry", "params_hash"]


class VersionError(RuntimeError):
    pass


def _canonical(params: Mapping[str, Decimal]) -> str:
    return json.dumps({k: format(v, "f") for k, v in sorted(params.items())}, separators=(",", ":"))


def params_hash(params: Mapping[str, Decimal]) -> str:
    return hashlib.sha256(_canonical(params).encode()).hexdigest()


@dataclass(frozen=True)
class StrategyVersion:
    strategy_id: str
    tag: str
    params: Mapping[str, Decimal]
    params_hash: str
    created_at: datetime
    parent_tag: str | None
    origin: str  # baseline | optimizer | distillation | manual
    note: str = ""

    def to_doc(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "tag": self.tag,
            "params": {k: format(v, "f") for k, v in sorted(self.params.items())},
            "params_hash": self.params_hash,
            "created_at": self.created_at.isoformat(),
            "parent_tag": self.parent_tag,
            "origin": self.origin,
            "note": self.note,
        }

    @classmethod
    def from_doc(cls, doc: Mapping[str, Any]) -> StrategyVersion:
        return cls(
            doc["strategy_id"],
            doc["tag"],
            {k: Decimal(v) for k, v in doc["params"].items()},
            doc["params_hash"],
            datetime.fromisoformat(doc["created_at"]),
            doc.get("parent_tag"),
            doc["origin"],
            doc.get("note", ""),
        )


@dataclass(frozen=True)
class LiveChange:
    tag: str
    at: datetime
    by: str
    reason: str
    bad: bool = (
        False  # set when the version was demoted or rolled back: never a rollback target again
    )


class VersionRegistry:
    def __init__(self, store: LearningStore) -> None:
        self._store = store

    # ------------------------------------------------------------------ index
    def _index(self, strategy_id: str) -> dict[str, Any]:
        return self._store.get(f"versions.{strategy_id}") or {"tags": [], "live": []}

    def _save_index(self, strategy_id: str, index: dict[str, Any]) -> None:
        self._store.put(f"versions.{strategy_id}", index)

    # ------------------------------------------------------------------ versions
    def register(
        self,
        strategy_id: str,
        params: Mapping[str, Decimal],
        *,
        base_version: str,
        origin: str,
        now: datetime,
        parent_tag: str | None = None,
        note: str = "",
    ) -> StrategyVersion:
        """Freeze ``params`` as a new version (or return the identical existing one)."""
        digest = params_hash(params)
        index = self._index(strategy_id)
        for tag in index["tags"]:
            existing = self.get(strategy_id, tag)
            if existing.params_hash == digest:
                return existing
        tag = base_version if not index["tags"] else f"{base_version}-r{len(index['tags'])}"
        if tag in index["tags"]:
            tag = f"{base_version}-r{len(index['tags']) + 1}"
        version = StrategyVersion(
            strategy_id, tag, dict(params), digest, now, parent_tag, origin, note
        )
        if (
            self._store.get(f"version.{strategy_id}.{tag}") is not None
        ):  # pragma: no cover - defensive
            raise VersionError(f"version {tag} of {strategy_id} already exists")
        self._store.put(f"version.{strategy_id}.{tag}", version.to_doc())
        index["tags"].append(tag)
        self._save_index(strategy_id, index)
        return version

    def get(self, strategy_id: str, tag: str) -> StrategyVersion:
        doc = self._store.get(f"version.{strategy_id}.{tag}")
        if doc is None:
            raise VersionError(f"{strategy_id} has no version {tag!r}")
        version = StrategyVersion.from_doc(doc)
        if params_hash(version.params) != version.params_hash:
            raise VersionError(
                f"{strategy_id} version {tag} does not match its recorded hash: refusing to use it"
            )
        return version

    def versions(self, strategy_id: str) -> list[StrategyVersion]:
        return [self.get(strategy_id, t) for t in self._index(strategy_id)["tags"]]

    # ------------------------------------------------------------------ live pointer
    def history(self, strategy_id: str) -> list[LiveChange]:
        return [
            LiveChange(
                e["tag"],
                datetime.fromisoformat(e["at"]),
                e["by"],
                e["reason"],
                bool(e.get("bad", False)),
            )
            for e in self._index(strategy_id)["live"]
        ]

    def live(self, strategy_id: str) -> StrategyVersion | None:
        history = self.history(strategy_id)
        return self.get(strategy_id, history[-1].tag) if history else None

    def set_live(
        self, strategy_id: str, tag: str, *, by: str, now: datetime, reason: str
    ) -> StrategyVersion:
        version = self.get(strategy_id, tag)
        index = self._index(strategy_id)
        index["live"].append(
            {"tag": tag, "at": now.isoformat(), "by": by, "reason": reason, "bad": False}
        )
        self._save_index(strategy_id, index)
        return version

    def rollback(self, strategy_id: str, *, by: str, now: datetime, reason: str) -> StrategyVersion:
        """Make the last good earlier live version live again and mark the current one bad.

        Raises :class:`VersionError` when there is nothing to go back to (the caller must then pause the strategy).
        """
        index = self._index(strategy_id)
        history = index["live"]
        if len(history) < 2:
            raise VersionError(f"{strategy_id} has no earlier version to roll back to")
        current = history[-1]["tag"]
        bad_tags = {e["tag"] for e in history if e.get("bad")} | {current}
        target = next((e for e in reversed(history[:-1]) if e["tag"] not in bad_tags), None)
        if target is None:
            raise VersionError(f"{strategy_id} has no earlier good version to roll back to")
        for entry in history:
            if entry["tag"] == current:
                entry["bad"] = (
                    True  # every time it was live: it can never be a rollback target again
                )
        history.append(
            {
                "tag": target["tag"],
                "at": now.isoformat(),
                "by": by,
                "reason": f"rollback: {reason}",
                "bad": False,
            }
        )
        self._save_index(strategy_id, index)
        return self.get(strategy_id, target["tag"])
