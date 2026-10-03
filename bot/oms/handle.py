"""An adapter as the OMS sees it: circuit breaker, single reconnect owner, heartbeat, auth block.

Every call to a broker goes through :meth:`AdapterHandle.call`.  Nothing else in the OMS touches an
adapter directly.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar

from bot.brokers.backoff import backoff_delays
from bot.brokers.base import (
    AdapterError,
    AmbiguousError,
    AuthError,
    BrokerAdapter,
    BrokerOrder,
    RateLimitError,
    TransientError,
)
from bot.core.clock import Clock
from bot.core.instruments import InstrumentSpec
from bot.core.orders import Position
from bot.oms.circuit import CircuitBreaker, CircuitState
from bot.oms.config import OmsConfig
from bot.oms.errors import AdapterBlockedError
from bot.risk.alerts import Alert, AlertLevel, AlertSink
from bot.risk.heartbeat import HeartbeatRegistry

__all__ = ["AdapterHandle"]

T = TypeVar("T")


class AdapterHandle:
    def __init__(
        self,
        adapter: BrokerAdapter,
        config: OmsConfig,
        clock: Clock,
        alerts: AlertSink,
        heartbeats: HeartbeatRegistry,
        *,
        sleep: Callable[..., Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.adapter = adapter
        self.name = adapter.name
        self.config, self.clock, self.alerts, self.heartbeats, self._sleep = (
            config,
            clock,
            alerts,
            heartbeats,
            sleep,
        )
        self.circuit = CircuitBreaker(
            config.circuit_failures, config.circuit_window, config.circuit_cooldown
        )
        self.blocked_reason: str | None = None  # auth failure: every call is refused
        self.restart_window = (
            False  # the broker's scheduled restart (IBKR): unreachable is expected
        )
        self.entries_blocked: str | None = (
            None  # session expiring: new entries refused, exits/stops live
        )
        self._reconnect_lock = asyncio.Lock()  # one reconnect owner per adapter (bug class #14)
        self.beat_name = f"broker:{self.name}"
        if self.beat_name not in heartbeats.components:
            heartbeats.register(
                self.beat_name, max_silence=config.reconcile_interval * 3, adapter=self.name
            )

    # ------------------------------------------------------------------ state
    @property
    def usable(self) -> bool:
        return (
            self.blocked_reason is None
            and self.circuit.state(self.clock.now()) is not CircuitState.OPEN
        )

    def block(self, reason: str) -> None:
        if self.blocked_reason != reason:
            self.blocked_reason = reason
            self.alerts.emit(
                Alert(
                    AlertLevel.CRITICAL,
                    "oms.adapter_blocked",
                    f"{self.name} blocked: {reason}",
                    self.clock.now(),
                )
            )

    def unblock(self) -> None:
        self.blocked_reason = None

    def beat(self) -> None:
        self.heartbeats.beat(self.beat_name, self.clock.now())

    # ------------------------------------------------------------------ calls
    async def call(self, fn: Callable[[], Awaitable[T]], *, op: str, protective: bool = False) -> T:
        """``protective``: an order that only reduces a position passes an open circuit (one more
        try at a failing broker is worth less than a position left without its exit; DECISIONS 93).
        An authentication block still refuses it."""
        now = self.clock.now()
        if self.blocked_reason is not None:
            raise AdapterBlockedError(f"{self.name} is blocked: {self.blocked_reason}")
        if not self.circuit.allow(now) and not protective:
            raise AdapterBlockedError(f"{self.name} circuit is open ({op})")
        try:
            result = await fn()
        except RateLimitError:
            raise  # throttled, not unhealthy
        except AuthError as exc:
            self.circuit.failure(self.clock.now())
            self.block(f"authentication failed: {exc}")
            raise
        except (TransientError, AmbiguousError):
            self.circuit.failure(self.clock.now())
            raise
        except AdapterError:
            self.circuit.success()  # the broker answered (a refusal is a healthy response)
            self.beat()
            raise
        except Exception as exc:  # not an adapter error: a bug, or an unwrapped library error
            # Every adapter call passes here: the one place that makes "unexpected" mean
            # "maybe sent", so the order system asks the broker instead of guessing, and the
            # adapter's circuit counts the failure.
            self.circuit.failure(self.clock.now())
            raise AmbiguousError(
                f"{self.name} {op} failed unexpectedly ({type(exc).__name__}): {exc}"
            ) from exc
        self.circuit.success()
        self.beat()
        return result

    # ------------------------------------------------------------------ typed conveniences
    async def open_orders(self) -> list[BrokerOrder]:
        return await self.call(self.adapter.open_orders, op="open_orders")

    async def positions(self) -> list[Position]:
        return await self.call(self.adapter.positions, op="positions")

    async def cancel_order(self, broker_order_id: str) -> None:
        await self.call(lambda: self.adapter.cancel_order(broker_order_id), op="cancel_order")

    async def instrument_master(self) -> list[InstrumentSpec]:
        return await self.call(self.adapter.instrument_master, op="instrument_master")

    async def reconnect(self, attempts: int = 5) -> bool:
        """The only place that reconnects.  Concurrent callers wait for the one in progress."""
        async with self._reconnect_lock:
            try:
                if (await self.adapter.health()).ok:
                    return True
            except Exception:  # noqa: S110 - a health probe that blows up is simply "not healthy"
                pass
            delays = backoff_delays(self.config.backoff_base, self.config.backoff_cap)
            for _ in range(attempts):
                try:
                    await self.adapter.connect()
                    if (await self.adapter.health()).ok:
                        self.circuit.success()
                        self.beat()
                        return True
                except AuthError as exc:
                    self.block(f"authentication failed: {exc}")
                    return False
                except Exception:  # noqa: S110 - any other failure to connect is just a failed attempt
                    pass
                await self._sleep(next(delays).total_seconds())
            return False
