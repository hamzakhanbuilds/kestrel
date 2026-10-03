"""Exact-arithmetic helpers (bug class #1: float rounding in prices and money).

Every price, quantity and amount in the system is a ``decimal.Decimal``.  This module is
the single boundary where raw ``float`` values are *recognised* so that they can be rejected;
that is why it carries the only ``nofloat`` pragmas in the protected packages.
"""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from enum import StrEnum

__all__ = [
    "ONE",
    "ZERO",
    "DecimalInputError",
    "RoundDirection",
    "ceil_to_multiple",
    "floor_to_multiple",
    "is_multiple_of",
    "quantize_to_step",
    "round_to_multiple",
    "to_decimal",
]

ZERO = Decimal(0)
ONE = Decimal(1)


class DecimalInputError(TypeError, ValueError):
    """A value could not be accepted as an exact decimal (float, bool, NaN, garbage string)."""


class RoundDirection(StrEnum):
    """Which way to round a value that is not already on the grid."""

    DOWN = "down"  # toward negative infinity (floor)
    UP = "up"  # toward positive infinity (ceiling)
    NEAREST = "nearest"  # half-even


def to_decimal(value: object) -> Decimal:
    """Convert ``int`` / ``str`` / ``Decimal`` to a finite ``Decimal``; reject everything else.

    Floats are rejected on purpose: ``Decimal(0.1)`` silently captures binary error.  Build the
    value from a string (``Decimal("0.1")``) or an integer instead.
    """
    if isinstance(value, bool):
        raise DecimalInputError("bool is not a valid decimal input")
    if isinstance(value, float):  # nofloat: allow (boundary guard that rejects float input)
        raise DecimalInputError(
            "float is not accepted for prices, quantities or money; "
            "pass a str or int (e.g. Decimal('0.1'))"
        )
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, str):
        try:
            result = Decimal(value.strip())
        except InvalidOperation as exc:
            raise DecimalInputError(f"not a valid decimal string: {value!r}") from exc
    else:
        raise DecimalInputError(f"unsupported type for decimal: {type(value).__name__}")
    if not result.is_finite():
        raise DecimalInputError("NaN and Infinity are not valid prices, quantities or amounts")
    return result


def floor_to_multiple(value: Decimal, step: Decimal) -> Decimal:
    """Largest multiple of ``step`` that is ``<= value``.  Exact; works for negatives."""
    _require_positive_step(step)
    quotient, remainder = divmod(value, step)  # truncates toward zero, remainder has value's sign
    if remainder < 0:
        quotient -= 1
    return quotient * step


def ceil_to_multiple(value: Decimal, step: Decimal) -> Decimal:
    """Smallest multiple of ``step`` that is ``>= value``.  Exact; works for negatives."""
    _require_positive_step(step)
    quotient, remainder = divmod(value, step)
    if remainder > 0:
        quotient += 1
    return quotient * step


def round_to_multiple(
    value: Decimal, step: Decimal, direction: RoundDirection = RoundDirection.NEAREST
) -> Decimal:
    """Round ``value`` onto the grid ``k * step`` in the given direction."""
    if direction is RoundDirection.DOWN:
        return floor_to_multiple(value, step)
    if direction is RoundDirection.UP:
        return ceil_to_multiple(value, step)
    _require_positive_step(step)
    low = floor_to_multiple(value, step)
    high = low if low == value else low + step
    below, above = value - low, high - value
    if below < above:
        return low
    if above < below:
        return high
    # exact tie: choose the even multiple (banker's rounding)
    return low if (low / step) % 2 == 0 else high


def is_multiple_of(value: Decimal, step: Decimal) -> bool:
    """True if ``value`` lies exactly on the grid ``k * step``."""
    _require_positive_step(step)
    return divmod(value, step)[1] == 0


def quantize_to_step(
    value: Decimal, exponent_step: Decimal, *, rounding: str = ROUND_HALF_EVEN
) -> Decimal:
    """Quantize to a decimal exponent such as ``Decimal("0.01")`` (for currency amounts)."""
    return value.quantize(exponent_step, rounding=rounding)


def _require_positive_step(step: Decimal) -> None:
    if not step.is_finite() or step <= 0:
        raise ValueError(f"step must be a positive finite decimal, got {step}")
