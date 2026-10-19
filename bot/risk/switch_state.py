"""Kill-switch states (kept apart from the controller so the engine can read them)."""

from __future__ import annotations

from enum import StrEnum
from typing import Protocol

__all__ = ["KillSwitchState", "KillSwitchStateReader"]


class KillSwitchState(StrEnum):
    ARMED = "armed"  # normal trading
    FREEZING = "freezing"  # cancelling orders
    FROZEN = "frozen"  # no new orders
    FLATTENING = "flattening"  # closing positions
    FLATTENED = "flattened"  # all positions closed
    FLATTEN_INCOMPLETE = "flatten_incomplete"  # some positions could not be closed yet

    @property
    def allows_new_orders(self) -> bool:
        return self is KillSwitchState.ARMED


class KillSwitchStateReader(Protocol):
    @property
    def state(self) -> KillSwitchState: ...

    def account_state(self, account: str) -> KillSwitchState:
        """One account's own hold (ARMED when it has none); the global state applies on top."""
        ...
