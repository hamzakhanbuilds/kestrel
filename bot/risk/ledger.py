"""Settlement-aware cash ledger (SPEC §8.3 check 8; bug class #18: trading on unsettled funds).

Sale proceeds in a T+N market are not spendable until they settle.  The ledger starts from the
broker's *settled* cash and tracks, per settlement date, the credits still in flight and the cash
already committed to working buy orders, so the Risk Engine never approves a buy against money the
account does not have yet.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from bot.core.enums import AssetClass, ProductType
from bot.core.money import Money

__all__ = ["PendingSettlement", "SettlementLedger", "is_leveraged"]

_CASH_PRODUCTS = frozenset({ProductType.CNC, ProductType.CASH})
_LEVERAGED_ASSETS = frozenset({AssetClass.FUTURE, AssetClass.CFD, AssetClass.FX})


def is_leveraged(product: ProductType, asset_class: AssetClass, *, short: bool = False) -> bool:
    """Margin-financed exposure: non-cash products, futures/CFD/FX, and *short* options.

    A bought option paid in full is a cash purchase (its loss is capped at the premium)."""
    if product not in _CASH_PRODUCTS or asset_class in _LEVERAGED_ASSETS:
        return True
    return asset_class is AssetClass.OPTION and short


@dataclass(frozen=True)
class PendingSettlement:
    amount: Money  # positive = cash arriving (sale proceeds), negative = cash leaving
    settles_on: date
    reference: str = ""


@dataclass
class SettlementLedger:
    settled_cash: Money
    pending: list[PendingSettlement] = field(default_factory=list)
    reserved: Money | None = None  # committed to working buy orders

    def __post_init__(self) -> None:
        if self.reserved is None:
            self.reserved = Money.zero(self.settled_cash.currency)
        for item in self.pending:
            if item.amount.currency != self.settled_cash.currency:
                raise ValueError("pending settlement currency differs from the ledger currency")

    @property
    def currency(self) -> str:
        return self.settled_cash.currency

    def add_pending(self, item: PendingSettlement) -> None:
        if item.amount.currency != self.currency:
            raise ValueError("pending settlement currency differs from the ledger currency")
        self.pending.append(item)

    def reserve(self, amount: Money) -> None:
        assert self.reserved is not None
        self.reserved = self.reserved + amount

    def available_to_buy(self, on: date) -> Money:
        """Cash that may fund a new purchase on ``on``: settled cash, plus credits settled by
        then, minus debits due by then and cash reserved for working buy orders.  Unsettled
        credits never count."""
        assert self.reserved is not None
        total = self.settled_cash - self.reserved
        for item in self.pending:
            if item.amount.amount < 0 or item.settles_on <= on:
                total = total + item.amount  # debits always count; credits only once settled
        return total

    def unsettled_credits(self, on: date) -> Money:
        return Money.total(
            (p.amount for p in self.pending if p.amount.amount > 0 and p.settles_on > on),
            self.currency,
        )
