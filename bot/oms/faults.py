"""Crash injection for the recovery tests.  In production ``FaultInjector.NONE`` does nothing."""

from __future__ import annotations

from bot.oms.errors import SimulatedCrash

__all__ = ["CRASH_POINTS", "FaultInjector"]

CRASH_POINTS = (
    "after_approved",  # order row persisted APPROVED, nothing sent
    "after_intent",  # SUBMITTING + write-ahead intent persisted, adapter not yet called
    "after_send",  # the adapter accepted the order, the outcome is not persisted yet
    "after_outcome",  # outcome persisted
    "after_fill_recorded",  # fill + position persisted, protection not yet updated
    "after_stop_intent",  # stop-order intent persisted, adapter not yet called
    "after_stop_placed",  # stop accepted by the broker, protection row not yet updated
)


class FaultInjector:
    def __init__(self) -> None:
        self._armed: dict[str, int] = {}
        self.hits: list[str] = []

    def arm(self, point: str, *, after: int = 0) -> None:
        if point not in CRASH_POINTS:
            raise ValueError(f"unknown crash point {point!r}")
        self._armed[point] = after

    def disarm(self) -> None:
        self._armed.clear()

    def hit(self, point: str) -> None:
        self.hits.append(point)
        if point in self._armed:
            if self._armed[point] <= 0:
                del self._armed[point]
                raise SimulatedCrash(point)
            self._armed[point] -= 1


FaultInjector.NONE = FaultInjector()  # type: ignore[attr-defined]
