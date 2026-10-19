"""Trading models: Signal, OrderRequest, Order, OrderAck, Fill, Position, AccountSummary.

All money/price/quantity fields are ``Decimal``; all timestamps are UTC.  Models are immutable -
state changes produce new objects (``Order.with_update``) so history can never be rewritten by
accident.  The Risk Engine's approval wrapper is added in Task 2; ``OrderRequest`` deliberately
has no way to bypass it (the OMS will only accept approved requests).
"""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from bot.core.enums import (
    Mode,
    OrderStatus,
    OrderType,
    ProductType,
    Side,
    Timeframe,
    TimeInForce,
)
from bot.core.ids import new_ulid
from bot.core.instruments import Instrument
from bot.core.money import Money
from bot.core.types import Dec, NonNegDec, PosDec, UtcDatetime

__all__ = [
    "AccountSummary",
    "Fill",
    "Liquidity",
    "Order",
    "OrderAck",
    "OrderRequest",
    "Position",
    "Signal",
]


class Signal(BaseModel):
    """A strategy's trade idea.  It always carries a stop; sizing belongs to the Risk Engine."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    signal_id: str = Field(default_factory=new_ulid)
    instrument: Instrument
    side: Side
    entry_type: OrderType = OrderType.MARKET
    entry_price: Dec | None = None
    stop_price: Dec  # required: a signal without a stop cannot be constructed
    target_price: Dec | None = None
    strategy_id: str
    strategy_version: str
    reason: str
    created_at: UtcDatetime
    timeframe: Timeframe | None = None
    confidence: Dec | None = None
    expires_at: UtcDatetime | None = None

    @field_validator("strategy_id", "strategy_version", "reason")
    @classmethod
    def _non_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must not be empty")
        return v

    @field_validator("confidence")
    @classmethod
    def _confidence_range(cls, v: Decimal | None) -> Decimal | None:
        if v is not None and not Decimal(0) <= v <= Decimal(1):
            raise ValueError("confidence must be within [0, 1]")
        return v

    @model_validator(mode="after")
    def _prices_consistent(self) -> Self:
        if self.entry_type not in (OrderType.MARKET, OrderType.LIMIT):
            raise ValueError("signals enter with MARKET or LIMIT only")
        if self.entry_type is OrderType.LIMIT and self.entry_price is None:
            raise ValueError("LIMIT entry requires entry_price")
        if self.expires_at is not None and self.expires_at <= self.created_at:
            raise ValueError("expires_at must be after created_at")
        sign = self.side.sign
        if self.entry_price is not None and (self.stop_price - self.entry_price) * sign >= 0:
            raise ValueError("stop must be on the losing side of the entry price")
        if self.target_price is not None:
            ref = self.entry_price if self.entry_price is not None else self.stop_price
            if (self.target_price - ref) * sign <= 0:
                raise ValueError("target must be on the winning side of the entry/stop")
            if (self.target_price - self.stop_price) * sign <= 0:
                raise ValueError("target must be beyond the stop")
        return self


class OrderRequest(BaseModel):
    """A request to place an order.  ``client_order_id`` carries the mode namespace."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    client_order_id: str
    mode: Mode
    instrument: Instrument
    side: Side
    order_type: OrderType
    quantity: PosDec
    limit_price: Dec | None = None
    stop_price: Dec | None = None
    trail_amount: PosDec | None = None
    time_in_force: TimeInForce = TimeInForce.DAY
    expire_at: UtcDatetime | None = None  # for GTD
    product: ProductType = ProductType.CASH
    reduce_only: bool = False  # True: may only reduce an existing position (exits, flattening)
    strategy_id: str
    strategy_version: str
    signal_id: str | None = None
    parent_client_order_id: str | None = None
    account_id: str | None = (
        None  # the one account this order is for; the approval token is bound to it
    )
    basket_id: str | None = None  # the multi-account trade this order is one leg of
    created_at: UtcDatetime

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if not self.client_order_id.startswith(self.mode.id_prefix):
            raise ValueError(
                f"client_order_id {self.client_order_id!r} does not carry the "
                f"{self.mode.value} namespace prefix {self.mode.id_prefix!r}"
            )
        ot = self.order_type
        if ot in (OrderType.LIMIT, OrderType.STOP_LIMIT) and self.limit_price is None:
            raise ValueError(f"{ot} requires limit_price")
        if ot in (OrderType.STOP, OrderType.STOP_LIMIT) and self.stop_price is None:
            raise ValueError(f"{ot} requires stop_price")
        if ot is OrderType.TRAILING_STOP and self.trail_amount is None:
            raise ValueError("TRAILING_STOP requires trail_amount")
        if ot is OrderType.MARKET and (self.limit_price is not None or self.stop_price is not None):
            raise ValueError("MARKET orders cannot carry limit/stop prices")
        if ot is OrderType.LIMIT and self.stop_price is not None:
            raise ValueError("LIMIT orders cannot carry a stop price")
        if self.time_in_force is TimeInForce.GTD and self.expire_at is None:
            raise ValueError("GTD orders require expire_at")
        return self


class Order(BaseModel):
    """An order's current state.  Persisted by the journal; transitions are owned by the OMS."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    request: OrderRequest
    status: OrderStatus = OrderStatus.PENDING_RISK
    broker_order_id: str | None = None
    filled_quantity: NonNegDec = Decimal(0)
    avg_fill_price: Dec | None = None
    reject_reason: str | None = None
    created_at: UtcDatetime
    updated_at: UtcDatetime

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        qty = self.request.quantity
        if self.filled_quantity > qty:
            raise ValueError("filled_quantity exceeds order quantity")
        if self.status is OrderStatus.FILLED and self.filled_quantity != qty:
            raise ValueError("FILLED order must be completely filled")
        if self.status is OrderStatus.PARTIALLY_FILLED and not 0 < self.filled_quantity < qty:
            raise ValueError("PARTIALLY_FILLED requires 0 < filled_quantity < quantity")
        if self.filled_quantity > 0 and self.avg_fill_price is None:
            raise ValueError("a filled order needs avg_fill_price")
        if self.updated_at < self.created_at:
            raise ValueError("updated_at precedes created_at")
        return self

    @property
    def client_order_id(self) -> str:
        return self.request.client_order_id

    @property
    def instrument(self) -> Instrument:
        return self.request.instrument

    @property
    def remaining_quantity(self) -> Decimal:
        return self.request.quantity - self.filled_quantity

    def with_update(self, **changes: Any) -> Order:
        """Return a validated copy with ``changes`` applied (models are immutable)."""
        data = self.model_dump()
        data.update(changes)
        return Order.model_validate(data)


class OrderAck(BaseModel):
    """A broker's acknowledgement (or rejection) of a submitted order."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    client_order_id: str
    broker_order_id: str | None = None
    status: OrderStatus
    received_at: UtcDatetime
    message: str | None = None


class Liquidity(StrEnum):
    MAKER = "maker"
    TAKER = "taker"


class Fill(BaseModel):
    """One execution.  ``(broker, fill_id)`` is unique; the journal ignores duplicates."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    fill_id: str
    broker: str
    client_order_id: str | None = None
    broker_order_id: str | None = None
    instrument_key: str
    side: Side
    quantity: PosDec
    price: Dec
    fees: Money | None = None
    fee_breakdown: dict[str, Money] = Field(default_factory=dict)
    liquidity: Liquidity | None = None
    exchange_ts: UtcDatetime
    receive_ts: UtcDatetime

    @model_validator(mode="after")
    def _has_reference(self) -> Self:
        if self.client_order_id is None and self.broker_order_id is None:
            raise ValueError("a fill must reference a client or broker order id")
        return self


class Position(BaseModel):
    """A net position.  ``quantity`` is signed: positive long, negative short."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    instrument: Instrument
    quantity: Dec
    avg_price: Dec
    mark_price: Dec | None = None
    unrealized_pnl: Money | None = None
    realized_pnl: Money | None = None
    product: ProductType = ProductType.CASH
    broker: str | None = None
    account_id: str | None = None
    updated_at: UtcDatetime

    @model_validator(mode="after")
    def _currencies(self) -> Self:
        for label, money in (("unrealized_pnl", self.unrealized_pnl),
                             ("realized_pnl", self.realized_pnl)):  # fmt: skip
            if money is not None and money.currency != self.instrument.currency:
                raise ValueError(
                    f"{label} currency {money.currency} differs from instrument currency "
                    f"{self.instrument.currency}; convert via FXService into base currency "
                    "at the account level"
                )
        return self

    @property
    def side(self) -> Side | None:
        if self.quantity > 0:
            return Side.BUY
        if self.quantity < 0:
            return Side.SELL
        return None

    @property
    def is_flat(self) -> bool:
        return self.quantity == 0


class AccountSummary(BaseModel):
    """Broker account snapshot, all amounts in the account's base currency."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    account_id: str
    broker: str
    equity: Money
    cash: Money
    margin_used: Money
    margin_available: Money
    unsettled_cash: Money | None = None  # T+N funds not yet spendable (bug class #18)
    buying_power: Money | None = None
    as_of: UtcDatetime

    @model_validator(mode="after")
    def _single_currency(self) -> Self:
        currency = self.equity.currency
        for name in ("cash", "margin_used", "margin_available", "unsettled_cash", "buying_power"):
            value = getattr(self, name)
            if value is not None and value.currency != currency:
                raise ValueError(f"{name} is {value.currency} but equity is {currency}")
        return self

    @property
    def currency(self) -> str:
        return self.equity.currency
