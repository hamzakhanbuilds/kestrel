"""SQLAlchemy table definitions for the journal (SPEC §7.1, §9).

``events`` is append-only (enforced by database triggers created in the migration) and forms a
hash chain so tampering is detectable.  ``orders``, ``fills``, ``positions_snapshots`` and
``trades`` are normalised views of the same history for fast queries.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from bot.core.journal.sqltypes import DecimalText, UtcDateTime

__all__ = [
    "Base",
    "EventRow",
    "FillRow",
    "KvStateRow",
    "MetaRow",
    "NonceRow",
    "OmsOrderRow",
    "OmsPositionRow",
    "OmsProtectionRow",
    "OrderRow",
    "PositionSnapshotRow",
    "TradeRow",
]

GENESIS_HASH = "0" * 64


class Base(DeclarativeBase):
    pass


class MetaRow(Base):
    """Key/value settings; ``mode`` pins the database to one operating mode (bug class #28)."""

    __tablename__ = "meta"

    key: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    value: Mapped[str] = mapped_column(sa.String(512))


class EventRow(Base):
    __tablename__ = "events"
    __table_args__ = (
        sa.Index("ix_events_ts", "ts"),
        sa.Index("ix_events_type_seq", "event_type", "seq"),
        sa.Index("ix_events_entity", "entity_type", "entity_id"),
        sa.Index("ix_events_intent", "intent_id", "phase"),
        sa.Index("ix_events_account", "account_id"),
        {"sqlite_autoincrement": True},
    )

    seq: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(sa.String(26), unique=True)
    ts: Mapped[datetime] = mapped_column(UtcDateTime)
    mode: Mapped[str] = mapped_column(sa.String(10))
    event_type: Mapped[str] = mapped_column(sa.String(40))
    phase: Mapped[str | None] = mapped_column(sa.String(10), nullable=True)
    intent_id: Mapped[str | None] = mapped_column(sa.String(26), nullable=True)
    entity_type: Mapped[str | None] = mapped_column(sa.String(32), nullable=True)
    entity_id: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    strategy_id: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    account_id: Mapped[str | None] = mapped_column(sa.String(40), nullable=True)
    basket_id: Mapped[str | None] = mapped_column(sa.String(40), nullable=True)
    payload: Mapped[str] = mapped_column(sa.Text)  # canonical JSON text (hashed as stored)
    prev_hash: Mapped[str] = mapped_column(sa.String(64))
    hash: Mapped[str] = mapped_column(sa.String(64), unique=True)


class OrderRow(Base):
    __tablename__ = "orders"
    __table_args__ = (
        sa.Index("ix_orders_status", "status"),
        sa.Index("ix_orders_broker_order_id", "broker_order_id"),
        sa.Index("ix_orders_instrument", "instrument_key"),
        sa.Index("ix_orders_parent", "parent_client_order_id"),
        sa.Index("ix_orders_strategy", "strategy_id"),
        sa.Index("ix_orders_account", "account_id"),
    )

    client_order_id: Mapped[str] = mapped_column(sa.String(40), primary_key=True)
    mode: Mapped[str] = mapped_column(sa.String(10))
    broker_order_id: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    status: Mapped[str] = mapped_column(sa.String(20))
    instrument_key: Mapped[str] = mapped_column(sa.String(80))
    side: Mapped[str] = mapped_column(sa.String(4))
    order_type: Mapped[str] = mapped_column(sa.String(16))
    time_in_force: Mapped[str] = mapped_column(sa.String(4))
    product: Mapped[str] = mapped_column(sa.String(8))
    quantity: Mapped[Decimal] = mapped_column(DecimalText)
    limit_price: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    stop_price: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    filled_quantity: Mapped[Decimal] = mapped_column(DecimalText)
    avg_fill_price: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    strategy_id: Mapped[str] = mapped_column(sa.String(64))
    strategy_version: Mapped[str] = mapped_column(sa.String(64))
    signal_id: Mapped[str | None] = mapped_column(sa.String(26), nullable=True)
    parent_client_order_id: Mapped[str | None] = mapped_column(sa.String(40), nullable=True)
    account_id: Mapped[str | None] = mapped_column(sa.String(40), nullable=True)
    basket_id: Mapped[str | None] = mapped_column(sa.String(40), nullable=True)
    reject_reason: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    request_json: Mapped[str] = mapped_column(sa.Text)  # exact OrderRequest for reconstruction
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime)


class FillRow(Base):
    __tablename__ = "fills"
    __table_args__ = (
        sa.UniqueConstraint("broker", "fill_id", name="uq_fills_broker_fill"),
        sa.Index("ix_fills_client_order", "client_order_id"),
        sa.Index("ix_fills_instrument", "instrument_key"),
        sa.Index("ix_fills_exchange_ts", "exchange_ts"),
    )

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)
    broker: Mapped[str] = mapped_column(sa.String(32))
    fill_id: Mapped[str] = mapped_column(sa.String(64))
    client_order_id: Mapped[str | None] = mapped_column(sa.String(40), nullable=True)
    broker_order_id: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    instrument_key: Mapped[str] = mapped_column(sa.String(80))
    side: Mapped[str] = mapped_column(sa.String(4))
    quantity: Mapped[Decimal] = mapped_column(DecimalText)
    price: Mapped[Decimal] = mapped_column(DecimalText)
    fees_amount: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    fees_currency: Mapped[str | None] = mapped_column(sa.String(10), nullable=True)
    fee_breakdown_json: Mapped[str] = mapped_column(sa.Text)
    liquidity: Mapped[str | None] = mapped_column(sa.String(8), nullable=True)
    exchange_ts: Mapped[datetime] = mapped_column(UtcDateTime)
    receive_ts: Mapped[datetime] = mapped_column(UtcDateTime)
    recorded_at: Mapped[datetime] = mapped_column(UtcDateTime)


class PositionSnapshotRow(Base):
    __tablename__ = "positions_snapshots"
    __table_args__ = (
        sa.Index("ix_possnap_snapshot", "snapshot_id"),
        sa.Index("ix_possnap_ts", "ts"),
        sa.Index("ix_possnap_instrument", "instrument_key"),
    )

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=True)
    snapshot_id: Mapped[str] = mapped_column(sa.String(26))
    ts: Mapped[datetime] = mapped_column(UtcDateTime)
    broker: Mapped[str] = mapped_column(sa.String(32))
    account_id: Mapped[str] = mapped_column(sa.String(64))
    instrument_key: Mapped[str] = mapped_column(sa.String(80))
    quantity: Mapped[Decimal] = mapped_column(DecimalText)
    avg_price: Mapped[Decimal] = mapped_column(DecimalText)
    mark_price: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    currency: Mapped[str] = mapped_column(sa.String(10))
    unrealized_pnl: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    realized_pnl: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    product: Mapped[str] = mapped_column(sa.String(8))


class TradeRow(Base):
    """One completed round trip with the attribution fields of SPEC §7.1."""

    __tablename__ = "trades"
    __table_args__ = (
        sa.Index("ix_trades_strategy", "strategy_id", "strategy_version"),
        sa.Index("ix_trades_closed_at", "closed_at"),
        sa.Index("ix_trades_instrument", "instrument_key"),
        sa.Index("ix_trades_regime", "market", "regime_label"),
        sa.Index("ix_trades_account", "account_id"),
    )

    trade_id: Mapped[str] = mapped_column(sa.String(26), primary_key=True)
    account_id: Mapped[str | None] = mapped_column(sa.String(40), nullable=True)
    basket_id: Mapped[str | None] = mapped_column(sa.String(40), nullable=True)
    strategy_id: Mapped[str] = mapped_column(sa.String(64))
    strategy_version: Mapped[str] = mapped_column(sa.String(64))
    parameters_hash: Mapped[str | None] = mapped_column(sa.String(64), nullable=True)
    instrument_key: Mapped[str] = mapped_column(sa.String(80))
    market: Mapped[str] = mapped_column(sa.String(12))
    regime_label: Mapped[str | None] = mapped_column(sa.String(40), nullable=True)
    side: Mapped[str] = mapped_column(sa.String(4))
    quantity: Mapped[Decimal] = mapped_column(DecimalText)
    signal_ts: Mapped[datetime] = mapped_column(UtcDateTime)
    order_ts: Mapped[datetime] = mapped_column(UtcDateTime)
    entry_fill_ts: Mapped[datetime] = mapped_column(UtcDateTime)
    closed_at: Mapped[datetime] = mapped_column(UtcDateTime)
    expected_entry_price: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    actual_entry_price: Mapped[Decimal] = mapped_column(DecimalText)
    exit_price: Mapped[Decimal] = mapped_column(DecimalText)
    slippage: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    costs: Mapped[Decimal] = mapped_column(DecimalText)  # commissions + taxes + fees, base ccy
    mae: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    mfe: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    holding_seconds: Mapped[int] = mapped_column(sa.Integer)
    ai_verdict: Mapped[str | None] = mapped_column(sa.String(16), nullable=True)
    ai_thesis: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    exit_reason: Mapped[str] = mapped_column(sa.String(40))
    instrument_currency: Mapped[str] = mapped_column(sa.String(10))
    base_currency: Mapped[str] = mapped_column(sa.String(10))
    pnl_instrument: Mapped[Decimal] = mapped_column(DecimalText)  # net P&L, instrument currency
    pnl_base: Mapped[Decimal] = mapped_column(DecimalText)  # net P&L, base currency


class KvStateRow(Base):
    """Mutable component state that must survive restarts (breakers, kill switch, ramp-up).

    Every change is *also* appended to ``events`` for the audit trail; this table only holds
    the latest value so start-up does not have to replay history.
    """

    __tablename__ = "kv_state"

    key: Mapped[str] = mapped_column(sa.String(128), primary_key=True)
    value: Mapped[str] = mapped_column(sa.Text)  # canonical JSON
    version: Mapped[int] = mapped_column(sa.Integer)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime)


class NonceRow(Base):
    """Consumed single-use approval-token nonces (a token can be used exactly once)."""

    __tablename__ = "approval_nonces"
    __table_args__ = (sa.Index("ix_nonces_expires", "expires_at"),)

    nonce: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    client_order_id: Mapped[str] = mapped_column(sa.String(40))
    expires_at: Mapped[datetime] = mapped_column(UtcDateTime)
    consumed_at: Mapped[datetime] = mapped_column(UtcDateTime)


class OmsOrderRow(Base):
    """OMS bookkeeping for an order: which adapter, why it exists and what it must protect."""

    __tablename__ = "oms_orders"
    __table_args__ = (
        sa.Index("ix_oms_orders_parent", "parent_id"),
        sa.Index("ix_oms_orders_basket", "basket_id"),
    )

    client_order_id: Mapped[str] = mapped_column(sa.String(40), primary_key=True)
    adapter: Mapped[str] = mapped_column(sa.String(40))
    kind: Mapped[str] = mapped_column(sa.String(16))  # entry|exit|flatten|stop|target|child|parent
    parent_id: Mapped[str | None] = mapped_column(sa.String(40), nullable=True)
    instrument_key: Mapped[str] = mapped_column(sa.String(80))
    strategy_id: Mapped[str] = mapped_column(sa.String(80))
    decision_id: Mapped[str | None] = mapped_column(sa.String(40), nullable=True)
    stop_price: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    target_price: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    risk_amount: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    freeze_quantity: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    group_id: Mapped[str | None] = mapped_column(sa.String(40), nullable=True)
    basket_id: Mapped[str | None] = mapped_column(sa.String(40), nullable=True)
    expected_price: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    # JSON: what the trade journal needs about the entry (signal time, parameters hash, AI verdict)
    attribution: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class OmsPositionRow(Base):
    """Net position per adapter and instrument, updated in the same transaction as each fill."""

    __tablename__ = "oms_positions"

    adapter: Mapped[str] = mapped_column(sa.String(40), primary_key=True)
    instrument_key: Mapped[str] = mapped_column(sa.String(80), primary_key=True)
    quantity: Mapped[Decimal] = mapped_column(DecimalText)  # signed
    avg_price: Mapped[Decimal] = mapped_column(DecimalText)
    strategy_id: Mapped[str] = mapped_column(sa.String(80))
    product: Mapped[str] = mapped_column(sa.String(12), default="CASH")
    opened_at: Mapped[datetime] = mapped_column(UtcDateTime)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime)
    # the price expected when the entry orders were handed to the broker (weighted like avg_price)
    expected_price: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    # fees paid to open what is still held (instrument currency), the order that opened it, and the
    # highest and lowest prices seen since (for MAE/MFE): SPEC §7.1
    entry_fees: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    entry_cid: Mapped[str | None] = mapped_column(sa.String(40), nullable=True)
    max_price: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    min_price: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    # the round trip so far (partial exits included); a trade is recorded when it is flat again
    closed_qty: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    entry_value: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    exit_value: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    realized_pnl: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    exit_fees: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)


class OmsProtectionRow(Base):
    """The protective stop (and optional target) for a position, so it can be rebuilt after a
    crash before any new signal is accepted (bug class #11)."""

    __tablename__ = "oms_protection"

    adapter: Mapped[str] = mapped_column(sa.String(40), primary_key=True)
    instrument_key: Mapped[str] = mapped_column(sa.String(80), primary_key=True)
    protects: Mapped[str] = mapped_column(sa.String(4))  # BUY = protects a long position
    stop_price: Mapped[Decimal] = mapped_column(DecimalText)
    target_price: Mapped[Decimal | None] = mapped_column(DecimalText, nullable=True)
    quantity: Mapped[Decimal] = mapped_column(DecimalText)
    kind: Mapped[str] = mapped_column(sa.String(12))  # native | synthetic
    stop_cid: Mapped[str | None] = mapped_column(sa.String(40), nullable=True)
    target_cid: Mapped[str | None] = mapped_column(sa.String(40), nullable=True)
    strategy_id: Mapped[str] = mapped_column(sa.String(80))
    product: Mapped[str] = mapped_column(sa.String(12), default="CASH")
    policy: Mapped[str | None] = mapped_column(sa.Text, nullable=True)  # JSON StopPolicy
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime)
