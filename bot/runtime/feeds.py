"""The loops that keep the bot informed: fills, quotes, bars, account snapshots and the clock check.

Each function runs forever under the :class:`~bot.runtime.supervisor.Supervisor` and **beats its heartbeat** only when it really
received something or checked something.  If a feed goes quiet its heartbeat expires and the Risk Engine blocks new orders by
itself, which is the fail-closed behaviour we want when we cannot see the market.

* **Fills:** the OMS owns the reconnecting.  A dropped stream (the adapter raises, or the stream ends) is followed by a jittered
  backoff, a *single* reconnect, and a catch-up of the executions missed in the gap (``catch_up_fills``): never two connections
  and never a silent hole (bug classes #10, #14).
* **Quotes:** each quote updates the freshness guard, the quote book and the OMS (stops watch prices); the ``feed`` heartbeat
  beats per quote.
* **Bars:** the adapter's history is polled for bars that have *completed*; each new one goes to the runner exactly once.
* **Accounts:** snapshots refresh every ``interval`` seconds (the Risk Engine refuses snapshots older than 120 s).
* **Clock:** an NTP check at start-up and every hour (bug class #25).
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from functools import partial

from bot.brokers.base import AdapterError
from bot.core.clock import Clock, ClockCheck, check_clock
from bot.core.enums import Timeframe
from bot.core.instruments import Instrument
from bot.core.market import Bar
from bot.data.freshness import FreshnessGuard
from bot.oms.errors import AdapterBlockedError
from bot.oms.manager import OrderManager
from bot.risk.alerts import AlertLevel
from bot.runtime.runner import StrategyRunner
from bot.runtime.state import AccountBook, ClockState, QuoteBook

__all__ = [
    "backoff_delay",
    "poll_bars",
    "pump_fills",
    "pump_quotes",
    "refresh_accounts",
    "watch_clock",
]

Sleep = Callable[[float], Awaitable[None]]


def backoff_delay(
    attempt: int, *, base: float = 1.0, cap: float = 60.0, rng: random.Random | None = None
) -> float:
    """Exponential backoff with full jitter: ``uniform(0, min(cap, base * 2**attempt))`` (never exactly zero)."""
    ceiling = min(cap, base * (2 ** min(attempt, 20)))
    return max(0.05, (rng or random).uniform(0, ceiling))


async def pump_fills(
    oms: OrderManager,
    adapter: str,
    clock: Clock,
    *,
    sleep: Sleep = asyncio.sleep,
    rng: random.Random | None = None,
    stop: asyncio.Event | None = None,
) -> None:
    """Stream executions into the OMS; on any drop, back off, reconnect once and catch up what was missed."""
    broker = oms.handle(adapter).adapter
    since = clock.now()
    attempt = 0
    while stop is None or not stop.is_set():
        try:
            if attempt:
                await oms.catch_up_fills(adapter, since=since)
            async for fill in broker.stream_fills():
                attempt = 0
                since = min(since, fill.exchange_ts)
                await oms.on_fill(adapter, fill)
                since = fill.exchange_ts
            # a stream that ends is a disconnect
        except asyncio.CancelledError:
            raise
        except (AdapterError, AdapterBlockedError, ConnectionError, OSError) as exc:
            oms.alert(
                AlertLevel.WARNING,
                "runtime.fills_disconnected",
                f"{adapter}: fill stream dropped ({type(exc).__name__}); reconnecting",
            )
        attempt += 1
        await sleep(backoff_delay(attempt, rng=rng))


async def pump_quotes(
    oms: OrderManager,
    adapter: str,
    instruments: Sequence[Instrument],
    guard: FreshnessGuard,
    quotes: QuoteBook,
    clock: Clock,
    *,
    feed_heartbeat: str = "feed",
    sleep: Sleep = asyncio.sleep,
    rng: random.Random | None = None,
    stop: asyncio.Event | None = None,
) -> None:
    broker = oms.handle(adapter).adapter
    attempt = 0
    while stop is None or not stop.is_set():
        try:
            async for quote in broker.stream_quotes(list(instruments)):
                attempt = 0
                guard.on_quote(quote)
                quotes.update(quote)
                oms.risk.heartbeats.beat(feed_heartbeat, clock.now())
                await oms.on_quote(adapter, quote)
        except asyncio.CancelledError:
            raise
        except (AdapterError, AdapterBlockedError, ConnectionError, OSError) as exc:
            oms.alert(
                AlertLevel.WARNING,
                "runtime.quotes_disconnected",
                f"{adapter}: quote stream dropped ({type(exc).__name__}); reconnecting",
            )
        attempt += 1
        await sleep(backoff_delay(attempt, rng=rng))


async def poll_bars(
    oms: OrderManager,
    adapter: str,
    instruments: Sequence[Instrument],
    timeframe: Timeframe,
    runner: StrategyRunner,
    clock: Clock,
    *,
    interval: float = 30.0,
    lookback: timedelta | None = None,
    sleep: Sleep = asyncio.sleep,
    stop: asyncio.Event | None = None,
) -> None:
    """Hand each completed bar to the runner exactly once (the runner also de-duplicates)."""
    handle = oms.handle(adapter)
    window = lookback or max(timeframe.duration * 3, timedelta(days=5))
    delivered: dict[
        str, datetime
    ] = {}  # the newest bar handed over per instrument: the window is not re-fed on every poll
    while stop is None or not stop.is_set():
        now = clock.now()
        for inst in instruments:
            try:
                bars: list[Bar] = await handle.call(
                    partial(handle.adapter.history, inst, timeframe, now - window, now),
                    op="history",
                )
            except (AdapterError, AdapterBlockedError) as exc:
                oms.alert(
                    AlertLevel.WARNING,
                    "runtime.history_failed",
                    f"{inst.symbol}: {type(exc).__name__}",
                )
                continue
            for bar in sorted(bars, key=lambda b: b.exchange_ts):
                if bar.end_ts > now:  # only completed bars: a strategy never sees a forming one
                    continue
                if bar.exchange_ts <= delivered.get(inst.key, datetime.min.replace(tzinfo=UTC)):
                    continue
                await runner.on_bar(bar)
                delivered[inst.key] = bar.exchange_ts
        await sleep(interval)


async def refresh_accounts(
    oms: OrderManager,
    accounts: AccountBook,
    clock: Clock,
    *,
    interval: float = 30.0,
    sleep: Sleep = asyncio.sleep,
    stop: asyncio.Event | None = None,
) -> None:
    while stop is None or not stop.is_set():
        for name, handle in oms.handles.items():
            try:
                summary = await handle.call(handle.adapter.account_summary, op="account_summary")
            except (AdapterError, AdapterBlockedError) as exc:
                oms.alert(
                    AlertLevel.WARNING,
                    "runtime.account_unreadable",
                    f"{name}: {type(exc).__name__}",
                )
                if oms.settlement is not None:
                    oms.settlement.unreadable(name, type(exc).__name__)
                continue
            now = clock.now()
            accounts.update(name, summary, now)
            oms.risk.heartbeats.beat(f"broker:{name}", now)
            try:
                await oms.margin.check(name, summary)
            except Exception as exc:  # the monitor must never stop the account refresh
                oms.alert(AlertLevel.CRITICAL, "runtime.margin_monitor_failed", f"{name}: {exc!r}")
        await sleep(interval)


async def watch_clock(
    state: ClockState,
    oms: OrderManager,
    clock: Clock,
    servers: Sequence[str],
    max_drift_ms: object,
    *,
    interval: float = 3600.0,
    sleep: Sleep = asyncio.sleep,
    check: Callable[..., ClockCheck] = check_clock,
    stop: asyncio.Event | None = None,
) -> None:
    while stop is None or not stop.is_set():
        result: ClockCheck = await asyncio.to_thread(check, servers, max_drift_ms)  # type: ignore[arg-type]
        state.check, state.checked_at = result, clock.now()
        if not result.ok:
            oms.alert(AlertLevel.CRITICAL, "runtime.clock_drift", result.detail)
        await sleep(interval)
