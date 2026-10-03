"""A shared base for HTTP/REST broker adapters (the core of the Adapter SDK).

A new broker implements the ``_hooks`` below (translate its API to our models) and inherits the
rest of the :class:`~bot.brokers.base.BrokerAdapter` surface, with the behaviours the OMS relies on:

* ``place_order`` refuses a ``client_order_id`` the broker already has (duplicate guard, bug #2);
* ``order_status`` works from the broker-side reference, so it survives restarts;
* fills are polled from the broker's trade/execution history, de-duplicated by fill id, and
  ``executions_since`` lets the OMS recover a gap;
* quotes are polled; history and the instrument master are cached;
* calls before ``connect`` fail as ``TransientError`` ("did not reach the broker").

Hooks raise the error taxonomy of ``base.py`` (use ``bot.brokers.http.RestClient`` and an error
mapper, as the other adapters do).
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Sequence
from datetime import datetime, timedelta

from bot.brokers.base import (
    AdapterError,
    BrokerOrder,
    HealthStatus,
    NotSupportedError,
    OrderChanges,
    OrderRejectedError,
    TransientError,
)
from bot.core.clock import Clock, SystemClock
from bot.core.enums import Capability, Timeframe
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.market import Bar, Quote
from bot.core.orders import AccountSummary, Fill, OrderAck, OrderRequest, Position

__all__ = ["RestBrokerAdapter"]


class RestBrokerAdapter(ABC):
    name: str
    capabilities: frozenset[Capability]
    paper: bool = True
    max_ref_length: int = 128  # broker-side reference limit (Kite 20, Alpaca 128 ...)

    def __init__(
        self,
        *,
        clock: Clock | None = None,
        poll_seconds: float = 1.0,
        guard_duplicates: bool = True,
    ) -> None:
        self._clock: Clock = clock or SystemClock()
        self._poll = poll_seconds
        self._guard = guard_duplicates
        self._connected = False
        self._specs: dict[str, InstrumentSpec] = {}
        self._seen_fills: set[str] = set()

    # ------------------------------------------------------------------ hooks (broker specific)
    @abstractmethod
    async def _login(self) -> None:
        """Verify the credentials/session (raise ``AuthError``)."""

    @abstractmethod
    async def _ping(self) -> HealthStatus: ...

    @abstractmethod
    async def _account(self) -> AccountSummary: ...

    @abstractmethod
    async def _positions(self) -> list[Position]: ...

    @abstractmethod
    async def _open_orders(self) -> list[BrokerOrder]: ...

    @abstractmethod
    async def _order_by_ref(self, ref: str) -> BrokerOrder | None: ...

    @abstractmethod
    async def _place(self, req: OrderRequest, ref: str) -> OrderAck: ...

    @abstractmethod
    async def _cancel(self, broker_order_id: str) -> None: ...

    @abstractmethod
    async def _master(self) -> list[InstrumentSpec]: ...

    async def _modify(self, broker_order_id: str, changes: OrderChanges) -> OrderAck:
        raise NotSupportedError(f"{self.name} cannot modify orders; cancel and replace")

    async def _fills(self, since: datetime) -> list[Fill]:
        raise NotSupportedError(f"{self.name} exposes no execution history")

    async def _quotes(self, instruments: Sequence[Instrument]) -> list[Quote]:
        raise NotSupportedError(f"{self.name} has no polled quotes in this adapter")

    async def _bars(
        self, inst: Instrument, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        raise NotSupportedError(f"{self.name} history is not implemented")

    def _validate(self, req: OrderRequest) -> None:  # noqa: B027 - optional hook
        """Refuse shapes this broker cannot take (raise ``OrderRejectedError``)."""

    # ------------------------------------------------------------------ provided surface
    def client_ref(self, client_order_id: str) -> str:
        if len(client_order_id) <= self.max_ref_length:
            return client_order_id
        return client_order_id[-self.max_ref_length :]

    def _require(self) -> None:
        if not self._connected:
            raise TransientError(f"{self.name} adapter is not connected")

    async def connect(self) -> None:
        await self._login()
        await self.instrument_master()
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False

    async def health(self) -> HealthStatus:
        try:
            status = await self._ping()
        except AdapterError as exc:
            return HealthStatus(ok=False, detail=str(exc), checked_at=self._clock.now())
        return status.model_copy(update={"ok": status.ok and self._connected})

    async def account_summary(self) -> AccountSummary:
        self._require()
        return await self._account()

    async def positions(self) -> list[Position]:
        self._require()
        return await self._positions()

    async def open_orders(self) -> list[BrokerOrder]:
        self._require()
        return await self._open_orders()

    async def place_order(self, req: OrderRequest) -> OrderAck:
        self._require()
        self._validate(req)
        ref = self.client_ref(req.client_order_id)
        if self._guard and await self._order_by_ref(ref) is not None:
            raise OrderRejectedError(f"order {req.client_order_id} already exists", "DUPLICATE")
        return await self._place(req, ref)

    async def modify_order(self, broker_order_id: str, changes: OrderChanges) -> OrderAck:
        self._require()
        return await self._modify(broker_order_id, changes)

    async def cancel_order(self, broker_order_id: str) -> None:
        self._require()
        await self._cancel(broker_order_id)

    async def order_status(self, client_order_id: str) -> BrokerOrder | None:
        self._require()
        return await self._order_by_ref(self.client_ref(client_order_id))

    async def executions_since(self, since: datetime) -> list[Fill]:
        self._require()
        return sorted(await self._fills(since), key=lambda f: f.exchange_ts)

    async def stream_fills(self) -> AsyncIterator[Fill]:
        """Polls the execution history.  Raises on failure; the OMS owns reconnecting and catches
        up with ``executions_since``."""
        self._require()
        since = self._clock.now() - timedelta(seconds=30)
        while self._connected:
            started = self._clock.now()
            for fill in await self.executions_since(since):
                if fill.fill_id not in self._seen_fills:
                    self._seen_fills.add(fill.fill_id)
                    yield fill
            since = started - timedelta(seconds=10)
            await asyncio.sleep(self._poll)

    async def stream_quotes(self, instruments: list[Instrument]) -> AsyncIterator[Quote]:
        self._require()
        while self._connected:
            for quote in await self._quotes(instruments):
                yield quote
            await asyncio.sleep(self._poll)

    async def history(
        self, inst: Instrument, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        self._require()
        now = self._clock.now()
        bars = await self._bars(inst, tf, start, end)
        return sorted(
            (b for b in bars if start <= b.exchange_ts < end and b.end_ts <= now),
            key=lambda b: b.exchange_ts,
        )

    async def instrument_master(self) -> list[InstrumentSpec]:
        specs = await self._master()
        self._specs = {s.key: s for s in specs}
        return specs

    def spec_for(self, key: str) -> InstrumentSpec | None:
        return self._specs.get(key)
