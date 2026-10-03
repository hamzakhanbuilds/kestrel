"""SQLAlchemy column types that keep money exact and time unambiguous.

* ``DecimalText`` stores a ``Decimal`` as its canonical string.  SQLite has no decimal type and
  SQLAlchemy's ``Numeric`` would round-trip through ``float`` there (bug class #1), so every
  backend uses exact text.  Aggregation/analytics happen in Python/pandas, not SQL.
* ``UtcDateTime`` rejects naive datetimes, stores UTC, and always returns aware UTC datetimes
  (bug class #5).
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

import sqlalchemy as sa
from sqlalchemy.engine import Dialect

from bot.core.decimals import to_decimal

__all__ = ["DecimalText", "UtcDateTime"]


class DecimalText(sa.types.TypeDecorator[Decimal]):
    impl = sa.String(64)
    cache_ok = True

    def process_bind_param(self, value: Decimal | None, dialect: Dialect) -> str | None:
        if value is None:
            return None
        return format(to_decimal(value), "f")

    def process_result_value(self, value: Any, dialect: Dialect) -> Decimal | None:
        return None if value is None else to_decimal(str(value))


class UtcDateTime(sa.types.TypeDecorator[datetime]):
    impl = sa.DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
            raise ValueError("naive datetime rejected by the journal; timestamps must be UTC-aware")
        return value.astimezone(UTC)

    def process_result_value(self, value: Any, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        stamp = cast(datetime, value)
        if stamp.tzinfo is None:
            return stamp.replace(tzinfo=UTC)
        return stamp.astimezone(UTC)
