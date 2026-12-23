"""The whole of what a beta tester can share: this file is the contract for both ends.

The tester's bot builds these models and the monitor accepts nothing else.  The rule is an **allow-list**:

* every field is named here, and an unknown field rejects the whole message (``extra="forbid"``);
* every value is a short string with a strict pattern (or a fixed choice), so there is no free-text field in which a key, a note,
  an account number or an error message could travel;
* there is no field for credentials, account or broker identifiers, balances, positions, orders, strategy settings, AI text,
  logs, host names or file paths.

Adding a field here is a privacy decision: ``tests/sharing`` pins the list.
This module imports nothing from the rest of the bot, so the monitor can load it on its own.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

__all__ = ["MAX_BATCH", "MAX_BODY_BYTES", "PATH", "ShareBatch", "SharedTrade"]

PATH = "/v1/trades"
MAX_BATCH = 500
MAX_BODY_BYTES = 512 * 1024


def _real_time(value: str) -> str:
    datetime.fromisoformat(value)  # the pattern fixes the shape; this rejects month 13 and the like
    return value


Ref = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
Symbol = Annotated[
    str, StringConstraints(pattern=r"^[A-Z0-9_]{2,16}:[A-Z0-9][A-Za-z0-9 ._&/\-]{0,31}$")
]
Number = Annotated[str, StringConstraints(pattern=r"^-?[0-9]{1,18}(\.[0-9]{1,12})?$")]
Currency = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3,5}$")]
UtcTime = Annotated[
    str,
    StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{6})?\+00:00$"),
    AfterValidator(_real_time),
]


class SharedTrade(BaseModel):
    """One closed round trip."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, hide_input_in_errors=True)

    ref: Ref  # a hash of the local trade id, so a resend is not counted twice
    symbol: Symbol  # exchange and symbol, e.g. XNAS:AAPL
    side: Literal["buy", "sell"]  # the side that opened the trade
    quantity: Number
    entry_price: Number
    exit_price: Number
    pnl: Number  # net of costs, in ``currency``
    costs: Number  # commissions, taxes and fees, in ``currency``
    currency: Currency
    opened_at: UtcTime
    closed_at: UtcTime


class ShareBatch(BaseModel):
    """The body of the only request a tester's bot makes to the monitor."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, hide_input_in_errors=True)

    schema_version: Literal[1]
    mode: Literal["paper", "live"]
    trades: Annotated[list[SharedTrade], Field(max_length=MAX_BATCH)]
