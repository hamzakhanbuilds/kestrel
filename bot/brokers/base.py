"""The unified broker interface (SPEC §4.1) and the error taxonomy every adapter uses.

Deviations from the SPEC sketch (recorded in DECISIONS.md #36):

* ``order_status`` / ``open_orders`` return :class:`BrokerOrder` (what the *broker* knows), not
  ``Order``: an ``Order`` embeds the full ``OrderRequest`` including strategy metadata that a
  broker cannot return.  The OMS joins ``BrokerOrder`` with its own journal record.
* ``history`` returns ``list[Bar]`` (exact ``Decimal``), matching ``bot.data.MarketDataSource``,
  not a pandas ``DataFrame``.

Error taxonomy - the OMS decides what to do from the *type* of exception:

* ``TransientError``  - the request definitely did **not** reach the broker; safe to retry.
* ``AmbiguousError``  - the request **may** have reached the broker (timeout after send, 5xx on
  a submit, dropped connection).  The OMS must call ``order_status(client_order_id)`` before
  any retry.
* ``OrderRejectedError`` - the broker definitely refused the order; never retry unchanged.
* ``RateLimitError``  - throttled; nothing was processed; retry after ``retry_after``.
* ``AuthError``       - the session/token expired or is invalid: block new orders, alert, re-login.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from bot.core.enums import Capability, OrderStatus, OrderType, Side, Timeframe, TimeInForce
from bot.core.instruments import Instrument, InstrumentSpec
from bot.core.market import Bar, Quote
from bot.core.orders import AccountSummary, Fill, OrderAck, OrderRequest, Position
from bot.core.types import Dec, NonNegDec, PosDec, UtcDatetime

__all__ = [
    "AdapterError",
    "AmbiguousError",
    "AuthError",
    "BrokerAdapter",
    "BrokerOrder",
    "HealthStatus",
    "NotSupportedError",
    "OrderChanges",
    "OrderRejectedError",
    "RateLimitError",
    "TransientError",
]


class AdapterError(RuntimeError):
    """Base class for adapter failures."""


class TransientError(AdapterError):
    """Request did not reach the broker (connection refused, DNS, local rate limiter...)."""


class AmbiguousError(AdapterError):
    """Request may or may not have been processed.  Query ``order_status`` before retrying."""


class OrderRejectedError(AdapterError):
    """The broker refused the order.  ``code`` carries the broker's own reason code/text."""

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class RateLimitError(AdapterError):
    def __init__(self, message: str, retry_after: timedelta | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class AuthError(AdapterError):
    """Credentials/session invalid or expired (bug class #15)."""


class NotSupportedError(AdapterError):
    """The broker cannot do this (see ``capabilities``)."""


class HealthStatus(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ok: bool
    detail: str
    checked_at: UtcDatetime
    latency_ms: NonNegDec | None = None
    session_expires_at: UtcDatetime | None = None  # broker token/session expiry, if known
    restart_window: bool = False  # the broker is in its scheduled maintenance/restart window


class OrderChanges(BaseModel):
    """Fields that may be modified on a working order.  ``None`` means "leave unchanged"."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    quantity: PosDec | None = None
    limit_price: Dec | None = None
    stop_price: Dec | None = None
    order_type: OrderType | None = None
    time_in_force: TimeInForce | None = None


class BrokerOrder(BaseModel):
    """An order as the broker reports it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Our id if the broker can echo it in full, else ``None``.  ``client_ref`` is the reference
    # string the broker actually stores (Kite's tag is limited to 20 characters); the OMS matches on
    # ``adapter.client_ref(cid) == order.client_ref``.  Orders placed elsewhere have ``client_ref``
    # ``None`` or a foreign value and are treated as orphans.
    client_order_id: str | None
    client_ref: str | None = None
    broker_order_id: str
    status: OrderStatus
    instrument_key: str
    side: Side
    order_type: OrderType
    quantity: PosDec
    filled_quantity: NonNegDec = Decimal(0)
    avg_fill_price: Dec | None = None
    limit_price: Dec | None = None
    stop_price: Dec | None = None
    time_in_force: TimeInForce | None = None
    reject_reason: str | None = None
    updated_at: UtcDatetime
    raw_status: str | None = Field(default=None, description="the broker's own status text")

    @property
    def remaining_quantity(self) -> Decimal:
        return self.quantity - self.filled_quantity


@runtime_checkable
class BrokerAdapter(Protocol):
    name: str
    capabilities: frozenset[Capability]

    def client_ref(self, client_order_id: str) -> str:
        """The reference string this broker stores for ``client_order_id`` (identity when the
        broker supports long references)."""
        ...

    async def connect(self) -> None: ...

    async def disconnect(self) -> None: ...

    async def health(self) -> HealthStatus: ...

    async def account_summary(self) -> AccountSummary: ...

    async def positions(self) -> list[Position]: ...

    async def open_orders(self) -> list[BrokerOrder]: ...

    async def place_order(self, req: OrderRequest) -> OrderAck:
        """Submit.  ``req.client_order_id`` must be carried to the broker wherever it supports a
        reference field so ``order_status`` can find the order after a timeout."""
        ...

    async def modify_order(self, broker_order_id: str, changes: OrderChanges) -> OrderAck: ...

    async def cancel_order(self, broker_order_id: str) -> None: ...

    async def order_status(self, client_order_id: str) -> BrokerOrder | None:
        """Look an order up by *our* id.  ``None`` means the broker has no such order."""
        ...

    def stream_fills(self) -> AsyncIterator[Fill]: ...

    def stream_quotes(self, instruments: list[Instrument]) -> AsyncIterator[Quote]: ...

    async def history(
        self, inst: Instrument, tf: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]: ...

    async def instrument_master(self) -> list[InstrumentSpec]: ...
