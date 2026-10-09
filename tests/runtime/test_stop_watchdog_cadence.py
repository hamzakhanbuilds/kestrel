"""The stop watchdog's heartbeat must hold between OMS cycles (BUG-051).

``oms.stops`` goes silent after 10 s, but the OMS cycle runs every 45 s: before the fix the heartbeat was missing about three
quarters of the time, and the Risk Engine rejects new entries *and exits* while a heartbeat is missing.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

from bot.oms.protection import STOP_HEARTBEAT
from tests.runtime.test_feeds_app import make_app


async def test_bug_051_the_stop_heartbeat_never_lapses_between_oms_cycles(
    tmp_path: Path, registry: Any
) -> None:
    app, _ = make_app(tmp_path, registry)
    limit = app.oms.config.stop_heartbeat_max_silence
    lapsed: list[float] = []
    elapsed = 0.0

    async def clocked_sleep(seconds: float) -> None:
        nonlocal elapsed
        assert seconds <= limit.total_seconds() / 2, f"sleeps {seconds}s against a {limit} limit"
        app.clock.advance(timedelta(seconds=seconds))  # type: ignore[attr-defined]
        elapsed += seconds
        if STOP_HEARTBEAT in app.system.heartbeats.status(app.clock.now()).missing:
            lapsed.append(elapsed)
        if elapsed >= 300:  # more than six production-length OMS cycles
            app.stop_event.set()

    app.sleep = clocked_sleep  # type: ignore[assignment]
    await app._stop_watchdog_loop()  # noqa: SLF001
    assert lapsed == [] and elapsed >= 300


async def test_bug_051_the_running_bot_starts_the_watchdog_loop(
    tmp_path: Path, registry: Any
) -> None:
    app, _ = make_app(tmp_path, registry)
    await app.start()
    try:
        task = app.supervisor._tasks.get("stop-watchdog")  # noqa: SLF001
        assert task is not None and not task.done()
    finally:
        await app.stop()
