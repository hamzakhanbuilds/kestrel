"""Plain records written to the normalised journal tables."""

from __future__ import annotations

from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from bot.core.enums import Side
from bot.core.ids import new_ulid
from bot.core.money import Money
from bot.core.types import Dec, PosDec, UtcDatetime

__all__ = ["PositionSnapshotEntry", "TradeRecord"]


class TradeRecord(BaseModel):
    """A completed round trip with the attribution fields of SPEC §7.1."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    trade_id: str = Field(default_factory=new_ulid)
    account_id: str | None = None  # the account the round trip happened on
    basket_id: str | None = None
    strategy_id: str
    strategy_version: str
    parameters_hash: str | None = None
    instrument_key: str
    market: str
    regime_label: str | None = None
    side: Side
    quantity: PosDec
    signal_ts: UtcDatetime
    order_ts: UtcDatetime
    entry_fill_ts: UtcDatetime
    closed_at: UtcDatetime
    expected_entry_price: Dec | None = None
    actual_entry_price: Dec
    exit_price: Dec
    slippage: Money | None = None
    costs: Money  # commissions + taxes + fees, in the base currency
    mae: Dec | None = None  # max adverse excursion
    mfe: Dec | None = None  # max favourable excursion
    holding_seconds: int = Field(ge=0)
    ai_verdict: str | None = None
    ai_thesis: str | None = None
    exit_reason: str
    pnl_instrument: Money  # net P&L in the instrument's currency
    pnl_base: Money  # net P&L in the base currency

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if not (self.signal_ts <= self.order_ts <= self.entry_fill_ts <= self.closed_at):
            raise ValueError("timestamps must satisfy signal <= order <= entry fill <= close")
        if self.costs.currency != self.pnl_base.currency:
            raise ValueError("costs must be expressed in the base currency")
        return self


class PositionSnapshotEntry(BaseModel):
    """One line of a stored positions snapshot (the journal keeps the instrument key only)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    snapshot_id: str
    ts: UtcDatetime
    broker: str
    account_id: str
    instrument_key: str
    quantity: Dec
    avg_price: Dec
    mark_price: Dec | None
    currency: str
    unrealized_pnl: Dec | None
    realized_pnl: Dec | None
    product: str
