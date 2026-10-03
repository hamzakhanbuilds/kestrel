"""Outage monitor (SPEC §8.3 system level): prolonged outages alert on their own, and can flatten the book.

The Risk Engine already refuses new orders while a heartbeat is missing.  It used to report a *prolonged* outage only while it was
evaluating an order, so a dead feed with no orders in flight went unreported.  This monitor runs on its own timer:

* a component silent beyond its ``prolonged_after`` (including one that never beat since it was registered) raises one CRITICAL
  alert when the outage starts and an INFO alert when it ends;
* the market-data feed is only expected to beat while one of the traded markets is in session, so a quiet night or weekend is
  not an outage;
* components configured with ``heartbeats.auto_flatten`` flatten the whole book through the kill switch once per outage (the
  kill switch then stays engaged until a person re-arms it with 2FA). Off by default.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from bot.core.clock import Clock
from bot.risk.alerts import Alert, AlertLevel, AlertSink
from bot.risk.heartbeat import HeartbeatRegistry

__all__ = ["FEED", "OutageMonitor"]

FEED = "feed"


class OutageMonitor:
    def __init__(
        self,
        heartbeats: HeartbeatRegistry,
        alerts: AlertSink,
        clock: Clock,
        *,
        markets_open: Callable[[], bool],
        flatten: Callable[[str], Awaitable[Any]] | None = None,
    ) -> None:
        self.heartbeats, self.alerts, self.clock = heartbeats, alerts, clock
        self.markets_open, self.flatten = markets_open, flatten
        self.active: set[str] = set()
        self.flattened: set[str] = set()

    def _alert(self, level: AlertLevel, code: str, message: str) -> None:
        self.alerts.emit(Alert(level, code, message, self.clock.now()))

    async def tick(self) -> set[str]:
        """One pass; returns the components currently in a prolonged outage."""
        status = self.heartbeats.status(self.clock.now())
        prolonged = set(status.prolonged)
        if FEED in prolonged and not self._markets_open():
            prolonged.discard(FEED)  # no market in session: silence is expected
        for name in sorted(prolonged - self.active):
            self._alert(
                AlertLevel.CRITICAL,
                "runtime.outage_prolonged",
                f"prolonged outage: {name} has been silent too long; new orders are blocked",
            )
        for name in sorted(self.active - prolonged):
            self._alert(AlertLevel.INFO, "runtime.outage_recovered", f"{name} is beating again")
        self.active = prolonged
        self.flattened &= prolonged  # a recovered component may flatten again on a later outage
        due = (set(status.flatten_requested) & prolonged) - self.flattened
        if due and self.flatten is not None:
            self.flattened |= due
            names = ", ".join(sorted(due))
            self._alert(
                AlertLevel.CRITICAL,
                "runtime.outage_flatten",
                f"auto-flatten: prolonged outage of {names}; closing every position "
                "(re-arm the kill switch with 2FA afterwards)",
            )
            try:
                await self.flatten(f"auto-flatten: prolonged outage of {names}")
            except Exception as exc:  # the kill switch reports its own failures; say this one too
                self._alert(
                    AlertLevel.CRITICAL,
                    "runtime.outage_flatten_failed",
                    f"auto-flatten could not run ({type(exc).__name__}: {exc}); flatten by hand",
                )
        return prolonged

    def _markets_open(self) -> bool:
        try:
            return self.markets_open()
        except Exception:  # unknown session: count it as open so a dead feed is still reported
            return True
