"""Supervision of the bot's long-running tasks (bug classes #14 reconnect storms, concurrency hardening).

Every background loop (fill and quote streams, bar polling, reconciliation, the learning jobs, Telegram, the control socket) runs
under a :class:`Supervisor`:

* an exception never disappears: it raises a CRITICAL alert, is counted, and the task is restarted with exponential backoff;
* a task that keeps crashing (``max_crashes`` within ``window``) is *given up on* with a CRITICAL alert, instead of restarting
  forever: the component's heartbeat then goes silent, which blocks new orders by itself (fail closed);
* ``stop`` cancels everything and waits, so shutdown never leaves a half-finished task writing to the journal.

A task's *return* is not a crash: one-shot jobs finish and are reported as ``done``.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from bot.core.clock import Clock
from bot.risk.alerts import Alert, AlertLevel, AlertSink

__all__ = ["Supervisor", "TaskStatus"]


@dataclass
class TaskStatus:
    name: str
    state: str = "starting"  # running | backoff | done | gave_up | stopped
    crashes: int = 0
    last_error: str | None = None
    restarts: int = 0
    recent: deque[datetime] = field(default_factory=lambda: deque(maxlen=50))


class Supervisor:
    def __init__(
        self,
        alerts: AlertSink,
        clock: Clock,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        backoff_base: float = 1.0,
        backoff_cap: float = 60.0,
        max_crashes: int = 8,
        window: timedelta = timedelta(minutes=10),
    ) -> None:
        self._alerts, self._clock, self._sleep = alerts, clock, sleep
        self._base, self._cap, self._max, self._window = (
            backoff_base,
            backoff_cap,
            max_crashes,
            window,
        )
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._status: dict[str, TaskStatus] = {}

    def spawn(
        self, name: str, factory: Callable[[], Awaitable[None]], *, restart: bool = True
    ) -> asyncio.Task[None]:
        if name in self._tasks and not self._tasks[name].done():
            raise ValueError(f"task {name!r} is already running")
        status = self._status[name] = TaskStatus(name)
        task = asyncio.get_running_loop().create_task(
            self._run(status, factory, restart), name=name
        )
        self._tasks[name] = task
        return task

    def _alert(self, level: AlertLevel, code: str, message: str, **details: object) -> None:
        with contextlib.suppress(Exception):  # alerting never takes the supervisor down
            self._alerts.emit(Alert(level, code, message, self._clock.now(), dict(details)))

    async def _run(
        self, status: TaskStatus, factory: Callable[[], Awaitable[None]], restart: bool
    ) -> None:
        delay = self._base
        while True:
            status.state = "running"
            try:
                await factory()
            except asyncio.CancelledError:
                status.state = "stopped"
                raise
            except Exception as exc:
                now = self._clock.now()
                status.crashes += 1
                status.last_error = f"{type(exc).__name__}: {exc}"[:300]
                status.recent.append(now)
                recent = [t for t in status.recent if now - t <= self._window]
                self._alert(
                    AlertLevel.CRITICAL,
                    "runtime.task_crashed",
                    f"background task {status.name} crashed: {status.last_error}",
                    task=status.name,
                    crashes=status.crashes,
                )
                if not restart or len(recent) >= self._max:
                    status.state = "gave_up"
                    if restart:
                        self._alert(
                            AlertLevel.CRITICAL,
                            "runtime.task_gave_up",
                            f"{status.name} crashed {len(recent)} times in {self._window}: not restarting; new orders stay blocked until it is fixed",
                            task=status.name,
                        )
                    return
                status.state = "backoff"
                try:
                    await self._sleep(delay)
                except asyncio.CancelledError:
                    status.state = "stopped"
                    raise
                delay = min(delay * 2, self._cap)
                status.restarts += 1
                continue
            status.state = "done"
            return

    def status(self) -> dict[str, TaskStatus]:
        return dict(self._status)

    def healthy(self) -> bool:
        return all(
            s.state in ("running", "backoff", "done", "starting") for s in self._status.values()
        )

    async def stop(self, timeout: float = 10.0) -> None:
        tasks = [t for t in self._tasks.values() if not t.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=timeout)
        for t in tasks:
            if t.done() and not t.cancelled():
                with contextlib.suppress(Exception):
                    t.exception()  # retrieved: a stray exception at shutdown must not print a warning
        for status in self._status.values():
            if status.state in ("running", "backoff", "starting"):
                status.state = "stopped"
