"""Shared enumerations.

All enums are ``StrEnum`` so they serialise to readable, stable strings in the journal, config
files and audit exports.
"""

from __future__ import annotations

from datetime import timedelta
from enum import StrEnum

__all__ = [
    "AssetClass",
    "Capability",
    "Mode",
    "OptionType",
    "OrderStatus",
    "OrderType",
    "ProductType",
    "Side",
    "TimeInForce",
    "Timeframe",
]


class Mode(StrEnum):
    """Operating mode (SPEC §1).  ``LIVE`` is the shipped default."""

    LIVE = "live"
    PAPER = "paper"
    BACKTEST = "backtest"
    SHADOW = "shadow"

    @classmethod
    def default(cls) -> Mode:
        return cls.LIVE

    @property
    def id_prefix(self) -> str:
        """Namespace prefix for client order IDs so modes can never collide (bug class #28)."""
        return _MODE_PREFIX[self]

    @property
    def uses_real_capital(self) -> bool:
        return self is Mode.LIVE

    @property
    def may_send_orders(self) -> bool:
        """SHADOW generates signals but never sends orders; BACKTEST uses a simulator."""
        return self in (Mode.LIVE, Mode.PAPER)


_MODE_PREFIX: dict[Mode, str] = {
    Mode.LIVE: "L-",
    Mode.PAPER: "P-",
    Mode.BACKTEST: "B-",
    Mode.SHADOW: "S-",
}


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"

    @property
    def opposite(self) -> Side:
        return Side.SELL if self is Side.BUY else Side.BUY

    @property
    def sign(self) -> int:
        return 1 if self is Side.BUY else -1


class OrderType(StrEnum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    STOP = "STOP"
    STOP_LIMIT = "STOP_LIMIT"
    TRAILING_STOP = "TRAILING_STOP"


class TimeInForce(StrEnum):
    DAY = "DAY"
    GTC = "GTC"
    IOC = "IOC"
    FOK = "FOK"
    GTD = "GTD"


class ProductType(StrEnum):
    """How a position is carried.  CNC/MIS/NRML are the Indian product codes."""

    CNC = "CNC"  # cash-and-carry delivery (India equities)
    MIS = "MIS"  # intraday, auto square-off (India)
    NRML = "NRML"  # normal carry-forward (India derivatives / commodities)
    CASH = "CASH"  # fully-paid cash account (non-India)
    MARGIN = "MARGIN"  # margin / leveraged account (non-India)


class AssetClass(StrEnum):
    EQUITY = "EQUITY"
    ETF = "ETF"
    INDEX = "INDEX"
    FUTURE = "FUTURE"
    OPTION = "OPTION"
    FX = "FX"
    CRYPTO = "CRYPTO"
    BOND = "BOND"
    COMMODITY = "COMMODITY"
    CFD = "CFD"

    @property
    def is_derivative(self) -> bool:
        return self in (AssetClass.FUTURE, AssetClass.OPTION)


class OptionType(StrEnum):
    CALL = "CALL"
    PUT = "PUT"


class OrderStatus(StrEnum):
    """Order lifecycle states (SPEC §9.1).  The transition rules live in ``bot.oms``."""

    PENDING_RISK = "PENDING_RISK"
    APPROVED = "APPROVED"
    SUBMITTING = "SUBMITTING"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    UNKNOWN = "UNKNOWN"  # ambiguous after a timeout/disconnect; must be resolved by status query

    @property
    def is_terminal(self) -> bool:
        return self in _TERMINAL

    @property
    def is_working(self) -> bool:
        """Order may still produce fills."""
        return self in (
            OrderStatus.SUBMITTING,
            OrderStatus.ACKNOWLEDGED,
            OrderStatus.PARTIALLY_FILLED,
            OrderStatus.UNKNOWN,
        )


_TERMINAL = frozenset(
    {OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED, OrderStatus.EXPIRED}
)


class Capability(StrEnum):
    """What a broker adapter can do (SPEC §4.1)."""

    EQUITY = "EQUITY"
    ETF = "ETF"
    OPTIONS = "OPTIONS"
    FUTURES = "FUTURES"
    FX = "FX"
    CFD = "CFD"
    CRYPTO = "CRYPTO"
    BONDS = "BONDS"
    SHORTING = "SHORTING"
    BRACKET = "BRACKET"
    OCO = "OCO"
    TRAILING = "TRAILING"
    ICEBERG = "ICEBERG"
    PAPER = "PAPER"
    FRACTIONAL = "FRACTIONAL"


class Timeframe(StrEnum):
    S1 = "1s"
    M1 = "1m"
    M5 = "5m"
    M15 = "15m"
    M30 = "30m"
    H1 = "1h"
    H4 = "4h"
    D1 = "1d"
    W1 = "1w"
    MN1 = "1M"

    @property
    def duration(self) -> timedelta:
        """Nominal bar length.  ``MN1`` is approximated as 30 days and is for display only."""
        return _TF_DURATION[self]

    @property
    def is_intraday(self) -> bool:
        return self in (
            Timeframe.S1, Timeframe.M1, Timeframe.M5, Timeframe.M15,
            Timeframe.M30, Timeframe.H1, Timeframe.H4,
        )  # fmt: skip


_TF_DURATION: dict[Timeframe, timedelta] = {
    Timeframe.S1: timedelta(seconds=1),
    Timeframe.M1: timedelta(minutes=1),
    Timeframe.M5: timedelta(minutes=5),
    Timeframe.M15: timedelta(minutes=15),
    Timeframe.M30: timedelta(minutes=30),
    Timeframe.H1: timedelta(hours=1),
    Timeframe.H4: timedelta(hours=4),
    Timeframe.D1: timedelta(days=1),
    Timeframe.W1: timedelta(weeks=1),
    Timeframe.MN1: timedelta(days=30),
}
