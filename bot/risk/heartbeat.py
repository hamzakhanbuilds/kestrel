"""System-level guards (SPEC §8.3 "System-level"): heartbeats and reconciliation flags.

* Every critical component (data feeds, broker connections, OMS, the Risk Engine itself) must
  beat regularly.  A component that never beat, or is silent longer than its limit, blocks new
  orders; a prolonged outage raises an alert and can request an auto-flatten.
* The OMS (Task 3) flags an adapter whose internal book does not reconcile with the broker; the
  Risk Engine then blocks orders on that adapter.  Flags persist across restarts.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timedelta

from bot.risk.state import StateStore

__all__ = ["HeartbeatRegistry", "HeartbeatStatus", "ReconciliationFlags"]


@dataclass(frozen=True)
class _Component:
    name: str
    max_silence: timedelta
    prolonged_after: timedelta
    auto_flatten: bool
    adapter: str | None  # which adapter it gates; None = gates everything
    gates_exits: bool = (
        True  # False: its silence blocks entries only (market data: a market exit needs no price)
    )


@dataclass(frozen=True)
class HeartbeatStatus:
    missing: tuple[str, ...]  # blocking: never beat or silent longer than max_silence
    prolonged: tuple[str, ...]  # silent longer than prolonged_after: alert
    flatten_requested: tuple[str, ...]  # prolonged components configured to auto-flatten

    @property
    def healthy(self) -> bool:
        return not self.missing


class HeartbeatRegistry:
    def __init__(self) -> None:
        self._components: dict[str, _Component] = {}
        self._last: dict[str, datetime] = {}
        self._registered: dict[str, datetime] = {}
        self._lock = threading.Lock()

    def register(
        self,
        name: str,
        *,
        max_silence: timedelta,
        prolonged_after: timedelta | None = None,
        auto_flatten: bool = False,
        adapter: str | None = None,
        at: datetime | None = None,
        gates_exits: bool = True,
    ) -> None:
        """``at`` (registration time) lets a component that never beat count as prolonged too."""
        with self._lock:
            self._components[name] = _Component(
                name,
                max_silence,
                prolonged_after or max_silence * 6,
                auto_flatten,
                adapter,
                gates_exits,
            )
            if at is not None:
                self._registered[name] = at

    def configure(
        self,
        name: str,
        *,
        auto_flatten: bool | None = None,
        prolonged_after: timedelta | None = None,
    ) -> None:
        """Change how a registered component's outage is handled (configuration at start-up)."""
        with self._lock:
            comp = self._components[name]
            self._components[name] = _Component(
                comp.name,
                comp.max_silence,
                prolonged_after or comp.prolonged_after,
                comp.auto_flatten if auto_flatten is None else auto_flatten,
                comp.adapter,
                comp.gates_exits,
            )

    def beat(self, name: str, at: datetime) -> None:
        with self._lock:
            if name not in self._components:
                raise KeyError(f"unknown heartbeat component: {name}")
            previous = self._last.get(name)
            if previous is None or at > previous:
                self._last[name] = at

    def status(
        self, now: datetime, adapter: str | None = None, *, for_exit: bool = False
    ) -> HeartbeatStatus:
        """Health of the components relevant to ``adapter`` (global ones always count).

        ``for_exit``: only the components that gate exits (market data does not)."""
        missing: list[str] = []
        prolonged: list[str] = []
        flatten: list[str] = []
        with self._lock:
            for comp in self._components.values():
                if adapter is not None and comp.adapter not in (None, adapter):
                    continue
                if for_exit and not comp.gates_exits:
                    continue
                last = self._last.get(comp.name)
                silence = None if last is None else now - last
                if silence is None or silence > comp.max_silence:
                    missing.append(comp.name)
                if silence is None and comp.name in self._registered:
                    # never beat since registration: the outage started then
                    silence = now - self._registered[comp.name]
                if silence is not None and silence > comp.prolonged_after:
                    prolonged.append(comp.name)
                    if comp.auto_flatten:
                        flatten.append(comp.name)
        return HeartbeatStatus(
            tuple(sorted(missing)), tuple(sorted(prolonged)), tuple(sorted(flatten))
        )

    @property
    def components(self) -> list[str]:
        with self._lock:
            return sorted(self._components)


class ReconciliationFlags:
    """Adapters whose book does not match the broker.  Set/cleared by the OMS; persisted."""

    _KEY = "reconciliation_flags"

    def __init__(self, store: StateStore) -> None:
        self._store = store
        loaded = store.load(self._KEY) or {}
        self._flags: dict[str, str] = dict(loaded.get("flags", {}))
        self._exits_ok: set[str] = set(loaded.get("exits_ok", [])) & set(self._flags)

    def flag(self, adapter: str, reason: str, *, exits_allowed: bool = False) -> None:
        """``exits_allowed``: the flag only means "could not compare" (the broker was
        unreachable), not "the books differ"; reduce-only exits stay possible (DECISIONS 93)."""
        self._flags[adapter] = reason
        if exits_allowed:
            self._exits_ok.add(adapter)
        else:
            self._exits_ok.discard(adapter)
        self._save()

    def clear(self, adapter: str) -> None:
        self._flags.pop(adapter, None)
        self._exits_ok.discard(adapter)
        self._save()

    def _save(self) -> None:
        self._store.save(self._KEY, {"flags": self._flags, "exits_ok": sorted(self._exits_ok)})

    def blocks_exits(self, adapter: str) -> bool:
        return adapter in self._flags and adapter not in self._exits_ok

    def reason(self, adapter: str) -> str | None:
        return self._flags.get(adapter)

    @property
    def flagged(self) -> dict[str, str]:
        return dict(self._flags)
