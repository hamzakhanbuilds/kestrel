"""Inputs to a risk decision.

The engine never fetches anything: callers (the strategy runner, the OMS, the kill switch) build a
``RiskContext`` from already-cached state - reconciled account snapshots, the book, the latest quote
and its freshness verdict, the FX service's cached rates.  Everything the engine decides is a
function of this context plus the engine's own persisted state, which is what makes decisions
deterministic and replayable from the journal.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Protocol

from bot.core.clock import ClockCheck
from bot.core.enums import Mode, ProductType, Side
from bot.core.instruments import InstrumentSpec
from bot.core.market import Quote
from bot.core.money import Money
from bot.core.orders import AccountSummary, Order, OrderRequest, Position
from bot.data.events import EventCalendar
from bot.data.freshness import FreshnessResult
from bot.data.fx import FXService
from bot.markets.types import MarketState
from bot.risk.ledger import SettlementLedger
from bot.risk.sizing import KellyInputs, VolTargetInputs

__all__ = [
    "AccountSnapshot",
    "BookPosition",
    "CorrelationProvider",
    "FlattenContext",
    "MarginEstimator",
    "PendingOrder",
    "RiskContext",
]


class CorrelationProvider(Protocol):
    def correlation(self, a: str, b: str) -> Decimal | None:
        """Rolling correlation of two instruments' returns, or ``None`` if unknown."""
        ...


MarginEstimator = Callable[[OrderRequest], Money | None]


@dataclass(frozen=True)
class AccountSnapshot:
    """The latest reconciled broker snapshot for one adapter/account."""

    adapter: str
    summary: AccountSummary
    reconciled: bool
    snapshot_at: datetime


@dataclass(frozen=True)
class BookPosition:
    adapter: str
    position: Position
    spec: InstrumentSpec
    mark_price: Decimal
    sector: str | None = None
    strategy_id: str | None = None
    stop_price: Decimal | None = None

    @property
    def key(self) -> str:
        return self.spec.key

    @property
    def side(self) -> Side | None:
        return self.position.side


@dataclass(frozen=True)
class PendingOrder:
    """A working order that is not yet (fully) filled; it counts toward exposure and cash."""

    adapter: str
    order: Order
    spec: InstrumentSpec
    sector: str | None = None


@dataclass(frozen=True)
class RiskContext:
    now: datetime
    trading_day: date  # the customer's trading date (breakers and ramp-up count days by it)
    mode: Mode
    adapter: str  # where the order will be sent
    accounts: tuple[AccountSnapshot, ...]
    spec: InstrumentSpec
    market: MarketState
    quote: Quote | None
    freshness: FreshnessResult | None
    fx: FXService
    events: EventCalendar | None
    product: ProductType
    book: tuple[BookPosition, ...] = ()
    pending: tuple[PendingOrder, ...] = ()
    atr: Decimal | None = None
    adv: Decimal | None = None  # average daily volume, in units of quantity
    volatility_percentile: Decimal | None = None  # 0-100, the market's current volatility rank
    sector: str | None = None
    correlations: CorrelationProvider | None = None
    margin_estimator: MarginEstimator | None = None
    cash_ledger: SettlementLedger | None = None
    clock_check: ClockCheck | None = None
    clock_checked_at: datetime | None = None
    options_opt_in: bool = False  # the strategy explicitly opted into options
    allocator_weight: Decimal = Decimal(1)
    kelly: KellyInputs | None = None
    vol_target: VolTargetInputs | None = None
    brokerage_profile: str | None = None
    tags: dict[str, str] = field(default_factory=dict)
    basket_id: str | None = None  # set when this order is one leg of a multi-account trade

    def account(self, adapter: str | None = None) -> AccountSnapshot | None:
        wanted = adapter or self.adapter
        for snapshot in self.accounts:
            if snapshot.adapter == wanted:
                return snapshot
        return None

    def position_quantity(self, instrument_key: str, adapter: str | None = None) -> Decimal:
        total = Decimal(0)
        for item in self.book:
            if item.key == instrument_key and (adapter is None or item.adapter == adapter):
                total += item.position.quantity
        return total


@dataclass(frozen=True)
class FlattenContext:
    """Minimal inputs for a kill-switch flatten order (market rules only)."""

    now: datetime
    mode: Mode
    adapter: str
    spec: InstrumentSpec
    market: MarketState
    position_quantity: Decimal  # signed, as held at the broker
    quote: Quote | None = None
