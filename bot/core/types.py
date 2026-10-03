"""Validated scalar types shared by every pydantic model in the system.

* ``Dec`` / ``PosDec`` / ``NonNegDec`` - exact decimals.  Floats, bools and NaN are rejected at
  the model boundary (bug class #1).
* ``UtcDatetime`` - timezone-aware datetimes normalised to UTC.  Naive datetimes are rejected
  (bug class #5).
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated

from pydantic import AfterValidator, BeforeValidator, Field

from bot.core.decimals import to_decimal

__all__ = ["Dec", "NonNegDec", "PosDec", "UtcDatetime", "require_utc"]


def require_utc(value: datetime) -> datetime:
    """Return ``value`` converted to UTC; raise for naive datetimes."""
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise ValueError("naive datetime rejected: all timestamps must be timezone-aware")
    return value.astimezone(UTC)


Dec = Annotated[Decimal, BeforeValidator(to_decimal)]
PosDec = Annotated[Decimal, BeforeValidator(to_decimal), Field(gt=0)]
NonNegDec = Annotated[Decimal, BeforeValidator(to_decimal), Field(ge=0)]
UtcDatetime = Annotated[datetime, AfterValidator(require_utc)]
