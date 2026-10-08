"""The strategy plugin interface (SPEC §6).

Strategies emit **signals** (with a stop and optionally a target) or **exit signals**.  They
never build orders and never size positions: sizing belongs to the Risk Engine.  The same
strategy code runs in LIVE, PAPER, SHADOW and BACKTEST.

Look-ahead safety: a strategy only receives a :class:`StrategyContext` that exposes *completed*
bars (``end_ts <= now``).  The backtester also proves, with a truncation-invariance test
(``bot.backtest.lookahead``), that signals at time *t* do not change when later data is removed.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol, runtime_checkable

from bot.core.decimals import RoundDirection
from bot.core.enums import Capability, OrderType, Side, Timeframe
from bot.core.instruments import InstrumentSpec
from bot.core.market import Bar, Quote
from bot.core.money import Money
from bot.core.options import OptionChain, OptionQuote
from bot.core.orders import Fill, Signal

__all__ = [
    "OPEN_MARKET",
    "ExitSignal",
    "MarketView",
    "OptionContext",
    "ParamDef",
    "ParamSpace",
    "Requirements",
    "SpreadSignal",
    "Strategy",
    "StrategyAction",
    "StrategyContext",
    "StrategyFactory",
]


@dataclass(frozen=True)
class ParamDef:
    """One tunable parameter and its search range (used by walk-forward optimisation)."""

    default: Decimal
    low: Decimal
    high: Decimal
    step: Decimal
    description: str = ""

    def grid(self) -> list[Decimal]:
        values, v = [], self.low
        while v <= self.high:
            values.append(v)
            v += self.step
        return values


ParamSpace = Mapping[str, ParamDef]


@dataclass(frozen=True)
class Requirements:
    exchanges: frozenset[str]  # markets the strategy is designed for (empty = any)
    timeframes: frozenset[Timeframe]
    capabilities: frozenset[Capability] = frozenset()
    min_capital: Money | None = None
    min_history_bars: int = 0


@dataclass(frozen=True)
class ExitSignal:
    """Ask to close (part of) a position: becomes a reduce-only order via the Risk Engine."""

    instrument_key: str
    reason: str
    strategy_id: str
    quantity: Decimal | None = None  # None: the whole position


@dataclass(frozen=True)
class SpreadSignal:
    """Open a defined-risk vertical credit spread (SPEC §6.7).

    Never a single option: the runner gives both legs to the Risk Engine as one decision and
    the order system opens them long leg first."""

    underlying_key: str
    long_leg: OptionQuote  # bought at its ask
    short_leg: OptionQuote  # sold at its bid
    bullish: bool  # True: bull put spread; False: bear call spread
    width: Decimal  # strike distance
    strategy_id: str
    strategy_version: str
    reason: str
    created_at: datetime


StrategyAction = Signal | ExitSignal | SpreadSignal


@dataclass(frozen=True)
class MarketView:
    """What a strategy is told about an instrument's market now (SPEC §4.3: a stock locked at a
    circuit must not be chased).  ``circuit_lock`` is "upper" (only buyers left), "lower" (only
    sellers) or "none"; an entry in the locked direction cannot execute and is not sent."""

    circuit_lock: str = "none"
    halted: bool = False

    def blocks(self, side: Side) -> bool:
        """Whether an entry on ``side`` would only chase a locked or halted market."""
        if self.halted:
            return True
        return (self.circuit_lock == "upper" and side is Side.BUY) or (
            self.circuit_lock == "lower" and side is Side.SELL
        )


OPEN_MARKET = MarketView()


class StrategyContext(Protocol):
    """Everything a strategy may look at.  Implemented by the backtester and the live runner."""

    @property
    def now(self) -> datetime: ...

    def bars(self, instrument_key: str, n: int | None = None) -> Sequence[Bar]:
        """The last ``n`` *completed* bars of the strategy's timeframe, oldest first."""
        ...

    def spec(self, instrument_key: str) -> InstrumentSpec: ...

    def position(self, instrument_key: str) -> Decimal:
        """Signed quantity currently held (0 if flat)."""
        ...

    def open_stop(self, instrument_key: str) -> Decimal | None:
        """The protective stop currently in force for the position, if any."""
        ...

    def equity(self) -> Money: ...

    def round_price(
        self, instrument_key: str, price: Decimal, direction: RoundDirection
    ) -> Decimal:
        """Round onto the instrument's tick grid (use for stops/targets/limit prices)."""
        ...

    def market(self, instrument_key: str) -> MarketView:
        """Circuit lock and halt state now (a backtest knows neither: an open market)."""
        ...


@runtime_checkable
class OptionContext(Protocol):
    """Implemented only by the live runner.

    A backtest has no option chains, so an option strategy handed any other context does nothing."""

    def option_chain(self, instrument_key: str) -> OptionChain | None:
        """A fresh chain for the underlying; ``None`` if none is loaded or it is old."""
        ...

    def has_spread(self, instrument_key: str) -> bool:
        """True while a spread on this underlying is opening, open or closing."""
        ...


class Strategy(ABC):
    """Base class.  Subclasses set ``id``/``version`` and implement ``on_bar``."""

    id: str = ""
    version: str = "1.0"

    def __init__(self, params: Mapping[str, Decimal] | None = None) -> None:
        space = self.parameters()
        supplied = dict(params or {})
        unknown = set(supplied) - set(space)
        if unknown:
            raise ValueError(f"{self.id}: unknown parameters {sorted(unknown)}")
        self.params: dict[str, Decimal] = {name: p.default for name, p in space.items()}
        for name, value in supplied.items():
            p = space[name]
            if not p.low <= value <= p.high:
                raise ValueError(f"{self.id}: {name}={value} outside [{p.low}, {p.high}]")
            self.params[name] = value

    # -- declared metadata -------------------------------------------------------------------
    @classmethod
    @abstractmethod
    def parameters(cls) -> ParamSpace: ...

    @classmethod
    @abstractmethod
    def requirements(cls) -> Requirements: ...

    def p(self, name: str) -> Decimal:
        return self.params[name]

    def pi(self, name: str) -> int:
        return int(self.params[name])

    # -- events -----------------------------------------------------------------------------
    @abstractmethod
    def on_bar(self, ctx: StrategyContext, instrument_key: str) -> Sequence[StrategyAction]:
        """A bar of ``instrument_key`` has completed.  Return signals/exits (or ``[]``)."""

    def on_quote(self, ctx: StrategyContext, quote: Quote) -> Sequence[StrategyAction]:
        return ()

    def on_fill(self, ctx: StrategyContext, fill: Fill) -> None:
        return None

    def on_session_open(self, ctx: StrategyContext, exchange: str) -> Sequence[StrategyAction]:
        return ()

    def on_session_close(self, ctx: StrategyContext, exchange: str) -> Sequence[StrategyAction]:
        return ()

    def update_stop(self, ctx: StrategyContext, instrument_key: str) -> Decimal | None:
        """Optionally return a *tighter* stop for an open position (trailing logic).  The engine
        ignores any value that would loosen the stop."""
        return None

    # -- helpers ------------------------------------------------------------------------------
    def make_signal(
        self,
        ctx: StrategyContext,
        instrument_key: str,
        side: Side,
        stop: Decimal,
        *,
        target: Decimal | None = None,
        reason: str,
        entry: Decimal | None = None,
    ) -> Signal:
        spec = ctx.spec(instrument_key)
        # Round the stop *away* from the entry (a long's stop down, a short's up) so it is never
        # closer than intended; targets round toward the entry (conservative).
        long = side is Side.BUY
        stop_px = ctx.round_price(
            instrument_key, stop, RoundDirection.DOWN if long else RoundDirection.UP
        )
        tgt = (
            ctx.round_price(
                instrument_key, target, RoundDirection.DOWN if long else RoundDirection.UP
            )
            if target is not None
            else None
        )
        entry_px = (
            ctx.round_price(
                instrument_key, entry, RoundDirection.DOWN if long else RoundDirection.UP
            )
            if entry is not None
            else None
        )
        return Signal(
            instrument=spec.instrument,
            side=side,
            entry_type=OrderType.LIMIT if entry_px is not None else OrderType.MARKET,
            entry_price=entry_px,
            stop_price=stop_px,
            target_price=tgt,
            strategy_id=self.id,
            strategy_version=self.version,
            reason=reason,
            created_at=ctx.now,
        )


StrategyFactory = Callable[[Mapping[str, Decimal] | None], Strategy]
