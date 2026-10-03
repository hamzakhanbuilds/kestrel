"""Numbers on the wire: a price or quantity is sent only if the broker reads exactly our value.

Several broker APIs want a JSON number, which is a binary float on their side.
``float(Decimal("189.35"))`` serialises as ``189.35`` and round-trips, but a value with more
significant digits than a float can hold would be silently rounded, and an order priced off the
tick grid is the kind of bug this product exists to prevent.  :func:`wire_number` refuses (as a
definite rejection, before anything is sent) any value that does not survive the conversion.
"""

from __future__ import annotations

from decimal import Decimal

from bot.brokers.base import OrderRejectedError

__all__ = ["wire_number"]


def wire_number(value: Decimal | int | float | str) -> float:
    """``value`` as a float for a JSON body; ``OrderRejectedError`` if the float differs from it."""
    number = float(value)
    if isinstance(value, Decimal) and (not value.is_finite() or Decimal(repr(number)) != value):
        raise OrderRejectedError(
            f"{value} cannot be sent as a number without changing it "
            "(more precision than the broker's API can hold)",
            "UNREPRESENTABLE",
        )
    return number
