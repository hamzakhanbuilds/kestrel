"""Skeleton adapter.  Every ``TODO`` is something the broker's *current official docs* must answer:
write the answer into ``docs/brokers/<name>.md`` before writing the code."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime
from decimal import Decimal

from bot.brokers.base import (
    BrokerOrder,
    HealthStatus,
    NotSupportedError,
    OrderChanges,
)
from bot.brokers.http import RestClient
from bot.brokers.ratelimit import RateLimiter, RateSpec
from bot.core.clock import Clock, SystemClock
from bot.core.enums import Capability, Timeframe
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.market import Bar, Quote
from bot.core.orders import AccountSummary, Fill, OrderAck, OrderRequest, Position

# TODO(docs): the broker's published limits.  Stay below them (bug class #13).
_RATES = {"orders": RateSpec(Decimal(5), 5), "default": RateSpec(Decimal(5), 5)}


class TemplateAdapter:
    name = "template"  # TODO: unique, lower-case
    capabilities = frozenset(
        {Capability.EQUITY, Capability.PAPER}
    )  # TODO: only what is really supported

    def __init__(self, *, clock: Clock | None = None, limiter: RateLimiter | None = None) -> None:
        self._clock: Clock = clock or SystemClock()
        self._connected = False
        self._rest = RestClient(
            "https://api.example-broker.test",  # TODO: base URL (paper and live differ?)
            headers=self._headers,
            limiter=limiter or RateLimiter(_RATES),
            error_mapper=None,  # TODO: map the broker's error JSON to AuthError / OrderRejectedError
        )

    def _headers(self) -> dict[str, str]:
        return {}  # TODO: auth headers.  Secrets only via bot.core.secrets.Secret, never logged.

    def client_ref(self, client_order_id: str) -> str:
        """The reference string the broker stores.  Identity if it accepts >= 28 characters,
        else derive a collision-safe shorter one (see ``zerodha/mapping.py``)."""
        return client_order_id

    async def connect(self) -> None:
        self._connected = True  # TODO: verify credentials/session; raise AuthError / TransientError

    async def disconnect(self) -> None:
        self._connected = False

    async def health(self) -> HealthStatus:
        return HealthStatus(ok=self._connected, detail="TODO", checked_at=self._clock.now())

    async def account_summary(self) -> AccountSummary:
        raise NotImplementedError  # TODO: equity (incl. unrealised P&L), cash, margin, unsettled cash

    async def positions(self) -> list[Position]:
        raise NotImplementedError  # TODO: never guess an instrument's identity (AdapterError if unknown)

    async def open_orders(self) -> list[BrokerOrder]:
        raise NotImplementedError

    async def place_order(self, req: OrderRequest) -> OrderAck:
        # TODO: (1) reject unsupported features with NotSupportedError BEFORE any request,
        #       (2) carry client_ref in the broker's reference field,
        #       (3) refuse a duplicate client_order_id (broker de-dupe is not guaranteed),
        #       (4) mutating=True on the HTTP call so a timeout becomes AmbiguousError.
        raise NotImplementedError

    async def modify_order(self, broker_order_id: str, changes: OrderChanges) -> OrderAck:
        raise NotImplementedError

    async def cancel_order(self, broker_order_id: str) -> None:
        raise NotImplementedError

    async def order_status(self, client_order_id: str) -> BrokerOrder | None:
        raise NotImplementedError  # None means "the broker has no such order" (not "unknown")

    async def stream_fills(self) -> AsyncIterator[Fill]:
        raise NotSupportedError("TODO")
        yield  # pragma: no cover  (makes this an async generator)

    async def stream_quotes(self, instruments: list[Instrument]) -> AsyncIterator[Quote]:
        raise NotSupportedError("TODO")
        yield  # pragma: no cover

    async def history(
        self, inst: Instrument, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        raise NotSupportedError("TODO")

    async def instrument_master(self) -> list[InstrumentSpec]:
        raise NotImplementedError  # lot, tick, expiry, multiplier come from here - never from code
