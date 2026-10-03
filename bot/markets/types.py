"""Shared value types for the market-rules layer."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from bot.core.instruments import PriceBand

__all__ = [
    "CircuitLock",
    "MarketState",
    "NormalizationError",
    "SessionKind",
    "SessionState",
    "Violation",
    "ViolationCode",
]


class ViolationCode(StrEnum):
    UNKNOWN_EXCHANGE = "UNKNOWN_EXCHANGE"
    INSTRUMENT_MISMATCH = "INSTRUMENT_MISMATCH"
    NOT_TRADABLE = "NOT_TRADABLE"
    HALTED = "HALTED"
    CIRCUIT_LOCK = "CIRCUIT_LOCK"
    SESSION_CLOSED = "SESSION_CLOSED"
    CALENDAR_UNKNOWN = "CALENDAR_UNKNOWN"
    ORDER_TYPE_NOT_SUPPORTED = "ORDER_TYPE_NOT_SUPPORTED"
    ORDER_TYPE_NOT_ALLOWED_IN_SESSION = "ORDER_TYPE_NOT_ALLOWED_IN_SESSION"
    PRODUCT_NOT_ALLOWED = "PRODUCT_NOT_ALLOWED"
    LOT_SIZE = "LOT_SIZE"
    MIN_QUANTITY = "MIN_QUANTITY"
    FRACTIONAL_NOT_ALLOWED = "FRACTIONAL_NOT_ALLOWED"
    NON_POSITIVE_PRICE = "NON_POSITIVE_PRICE"
    NEGATIVE_PRICE_NOT_ALLOWED = "NEGATIVE_PRICE_NOT_ALLOWED"
    NO_TICK_SIZE = "NO_TICK_SIZE"
    TICK_SIZE = "TICK_SIZE"
    PRICE_BAND = "PRICE_BAND"
    FREEZE_QUANTITY = "FREEZE_QUANTITY"
    SHORT_NOT_ALLOWED = "SHORT_NOT_ALLOWED"
    SHORT_SALE_RESTRICTED = "SHORT_SALE_RESTRICTED"
    MIS_CUTOFF = "MIS_CUTOFF"
    MISSING_MARKET_DATA = "MISSING_MARKET_DATA"
    RULES_STALE = "RULES_STALE"


@dataclass(frozen=True)
class Violation:
    """A reason an order must not be sent as-is.  Every violation blocks the order."""

    code: ViolationCode
    message: str
    field_name: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:
        return f"[{self.code.value}] {self.message}"


class NormalizationError(ValueError):
    """An order cannot be normalised into something valid (e.g. quantity rounds down to zero)."""

    def __init__(self, violations: list[Violation]) -> None:
        self.violations = violations
        super().__init__("; ".join(str(v) for v in violations))


class SessionKind(StrEnum):
    PRE_OPEN = "pre_open"
    OPENING_AUCTION = "opening_auction"
    CONTINUOUS = "continuous"
    CLOSING_AUCTION = "closing_auction"
    EXTENDED = "extended"  # pre-/post-market trading (US)
    POST_CLOSE = "post_close"


class SessionState(StrEnum):
    CLOSED = "closed"
    PRE_OPEN = "pre_open"
    OPENING_AUCTION = "opening_auction"
    CONTINUOUS = "continuous"
    CLOSING_AUCTION = "closing_auction"
    EXTENDED = "extended"
    POST_CLOSE = "post_close"
    UNKNOWN = "unknown"  # calendar not known for this date: fail closed

    @property
    def accepts_orders(self) -> bool:
        return self not in (SessionState.CLOSED, SessionState.UNKNOWN)


class CircuitLock(StrEnum):
    NONE = "none"
    UPPER = "upper"  # locked at upper circuit: nobody is selling, buys cannot fill
    LOWER = "lower"  # locked at lower circuit: nobody is buying, sells cannot fill


@dataclass(frozen=True)
class MarketState:
    """What the rule pack needs to know about the market *right now*.  ``as_of`` is UTC."""

    as_of: datetime
    last_price: Decimal | None = None
    prev_close: Decimal | None = None
    best_bid: Decimal | None = None
    best_ask: Decimal | None = None
    halted: bool = False
    circuit_lock: CircuitLock = CircuitLock.NONE
    price_band: PriceBand | None = None  # today's dynamic band (circuit / LULD), if known
    ssr_active: bool = False  # US Rule 201 short-sale restriction in force
    broker: str | None = None  # for broker-specific rules such as MIS square-off times

    def __post_init__(self) -> None:
        if self.as_of.tzinfo is None:
            raise ValueError("MarketState.as_of must be timezone-aware")
