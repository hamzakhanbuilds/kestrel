"""``Money``: an exact amount bound to a currency (bug class #19).

Arithmetic is only defined between amounts of the *same* currency; anything else raises
:class:`CurrencyMismatchError`.  Converting between currencies is deliberately impossible here:
it must go through ``bot.data.fx.FXService`` so that every conversion uses a fresh, sourced rate.
"""

from __future__ import annotations

from collections.abc import Iterable
from decimal import ROUND_HALF_EVEN, Decimal
from typing import overload

from pydantic import BaseModel, ConfigDict

from bot.core.currency import CurrencyCode, minor_unit_step
from bot.core.decimals import ZERO, to_decimal
from bot.core.types import Dec

__all__ = ["CurrencyMismatchError", "Money"]


class CurrencyMismatchError(ValueError):
    """Raised when arithmetic or comparison mixes two different currencies."""


class Money(BaseModel):
    """An immutable (amount, currency) pair."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    amount: Dec
    currency: CurrencyCode

    # ------------------------------------------------------------------ constructors
    @classmethod
    def zero(cls, currency: str) -> Money:
        return cls(amount=ZERO, currency=currency)

    @classmethod
    def of(cls, amount: object, currency: str) -> Money:
        """Build from an int/str/Decimal amount (floats are rejected)."""
        return cls(amount=to_decimal(amount), currency=currency)

    @classmethod
    def total(cls, items: Iterable[Money], currency: str) -> Money:
        """Sum ``items``; every item must be in ``currency``.  Empty input gives zero."""
        result = cls.zero(currency)
        for item in items:
            result = result + item
        return result

    # ------------------------------------------------------------------ helpers
    def _same(self, other: Money, op: str) -> None:
        if self.currency != other.currency:
            raise CurrencyMismatchError(
                f"cannot {op} {self.currency} and {other.currency}; convert via FXService first"
            )

    def is_zero(self) -> bool:
        return self.amount == 0

    def is_negative(self) -> bool:
        return self.amount < 0

    def rounded(self, rounding: str = ROUND_HALF_EVEN) -> Money:
        """Round to the currency's minor unit (e.g. 2 decimals for USD, 0 for JPY)."""
        step = minor_unit_step(self.currency)
        return Money(amount=self.amount.quantize(step, rounding=rounding), currency=self.currency)

    # ------------------------------------------------------------------ arithmetic
    def __add__(self, other: object) -> Money:
        if not isinstance(other, Money):
            return NotImplemented
        self._same(other, "add")
        return Money(amount=self.amount + other.amount, currency=self.currency)

    def __sub__(self, other: object) -> Money:
        if not isinstance(other, Money):
            return NotImplemented
        self._same(other, "subtract")
        return Money(amount=self.amount - other.amount, currency=self.currency)

    def __neg__(self) -> Money:
        return Money(amount=-self.amount, currency=self.currency)

    def __abs__(self) -> Money:
        return Money(amount=abs(self.amount), currency=self.currency)

    def __mul__(self, factor: object) -> Money:
        if isinstance(factor, Money):
            return NotImplemented  # Money * Money has no meaning
        return Money(amount=self.amount * to_decimal(factor), currency=self.currency)

    __rmul__ = __mul__

    @overload
    def __truediv__(self, divisor: Money) -> Decimal: ...

    @overload
    def __truediv__(self, divisor: int | str | Decimal) -> Money: ...

    def __truediv__(self, divisor: Money | int | str | Decimal) -> Decimal | Money:
        """``Money / scalar`` -> Money;  ``Money / Money`` (same currency) -> Decimal ratio."""
        if isinstance(divisor, Money):
            self._same(divisor, "divide")
            if divisor.amount == 0:
                raise ZeroDivisionError("division by zero money")
            return self.amount / divisor.amount
        scalar = to_decimal(divisor)
        if scalar == 0:
            raise ZeroDivisionError("division by zero")
        return Money(amount=self.amount / scalar, currency=self.currency)

    # ------------------------------------------------------------------ comparison
    # Equality is structural (different currencies are simply not equal).  Ordering across
    # currencies is meaningless and therefore raises.
    def __lt__(self, other: object) -> bool:
        if not isinstance(other, Money):
            return NotImplemented
        self._same(other, "compare")
        return self.amount < other.amount

    def __le__(self, other: object) -> bool:
        if not isinstance(other, Money):
            return NotImplemented
        self._same(other, "compare")
        return self.amount <= other.amount

    def __gt__(self, other: object) -> bool:
        if not isinstance(other, Money):
            return NotImplemented
        self._same(other, "compare")
        return self.amount > other.amount

    def __ge__(self, other: object) -> bool:
        if not isinstance(other, Money):
            return NotImplemented
        self._same(other, "compare")
        return self.amount >= other.amount

    def __str__(self) -> str:
        return f"{self.currency} {self.amount:f}"

    def __repr__(self) -> str:
        return f"Money({self.amount:f} {self.currency})"
