"""Option-chain model: the contracts of one underlying with their live prices (SPEC §6 strategy 7, gap G-03).

A chain is a snapshot: every contract carries its own specification (so it can be traded) and its own quote time.  The
strategy chooses strikes from it; the Risk Engine and the order system still see only ordinary instrument specs and quotes.
Nothing here estimates a price: a contract without a two-sided market has no ``mid`` and cannot be chosen.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Protocol

from bot.core.enums import OptionType
from bot.core.instruments import InstrumentSpec
from bot.core.market import Quote

__all__ = ["OptionChain", "OptionChainProvider", "OptionQuote"]


@dataclass(frozen=True)
class OptionQuote:
    spec: InstrumentSpec
    bid: Decimal | None
    ask: Decimal | None
    implied_vol: Decimal | None  # annualised, as a fraction (0.25 = 25 %)
    as_of: datetime  # the vendor's quote time, never the time we received it

    @property
    def two_sided(self) -> bool:
        return self.bid is not None and self.ask is not None and 0 < self.bid <= self.ask

    def to_quote(self, received: datetime) -> Quote:
        return Quote(
            instrument_key=self.spec.key,
            bid=self.bid,
            ask=self.ask,
            exchange_ts=self.as_of,
            receive_ts=received,
        )


@dataclass(frozen=True)
class OptionChain:
    underlying: str  # the underlying's symbol, e.g. "AAPL"
    as_of: datetime
    quotes: tuple[OptionQuote, ...]

    def expiries(self) -> list[date]:
        return sorted({q.spec.instrument.expiry for q in self.quotes if q.spec.instrument.expiry})

    def strikes(self, expiry: date, kind: OptionType) -> list[Decimal]:
        """Strikes with a two-sided market, ascending."""
        found = {
            q.spec.instrument.strike
            for q in self.quotes
            if q.two_sided
            and q.spec.instrument.expiry == expiry
            and q.spec.instrument.option_type is kind
            and q.spec.instrument.strike is not None
        }
        return sorted(s for s in found if s is not None)

    def get(self, expiry: date, kind: OptionType, strike: Decimal) -> OptionQuote | None:
        for q in self.quotes:
            inst = q.spec.instrument
            if inst.expiry == expiry and inst.option_type is kind and inst.strike == strike:
                return q
        return None

    def at_the_money_vol(self, expiry: date, kind: OptionType, spot: Decimal) -> Decimal | None:
        """Implied volatility of the contract nearest the money (the strategy's expected-move input)."""
        near: Sequence[OptionQuote] = [
            q
            for q in self.quotes
            if q.implied_vol is not None
            and q.spec.instrument.expiry == expiry
            and q.spec.instrument.option_type is kind
            and q.spec.instrument.strike is not None
        ]
        if not near:
            return None
        best = min(near, key=lambda q: abs((q.spec.instrument.strike or spot) - spot))
        return best.implied_vol


class OptionChainProvider(Protocol):
    """Implemented by an adapter that can list option contracts (checked at run time; others raise nothing)."""

    async def option_chain(
        self, underlying: str, *, expiry_from: date, expiry_to: date
    ) -> OptionChain: ...
