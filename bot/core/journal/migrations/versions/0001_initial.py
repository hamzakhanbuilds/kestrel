"""Initial journal schema: meta, events (append-only, hash-chained), orders, fills,
positions_snapshots, trades.

Revision ID: 0001
Revises:
"""

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

DEC = sa.String(64)  # DecimalText: exact decimals stored as canonical text
TS = sa.DateTime(timezone=True)  # UtcDateTime


def upgrade() -> None:
    op.create_table(
        "meta",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("value", sa.String(512), nullable=False),
    )

    op.create_table(
        "events",
        sa.Column("seq", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("event_id", sa.String(26), nullable=False),
        sa.Column("ts", TS, nullable=False),
        sa.Column("mode", sa.String(10), nullable=False),
        sa.Column("event_type", sa.String(40), nullable=False),
        sa.Column("phase", sa.String(10), nullable=True),
        sa.Column("intent_id", sa.String(26), nullable=True),
        sa.Column("entity_type", sa.String(32), nullable=True),
        sa.Column("entity_id", sa.String(64), nullable=True),
        sa.Column("strategy_id", sa.String(64), nullable=True),
        sa.Column("payload", sa.Text, nullable=False),
        sa.Column("prev_hash", sa.String(64), nullable=False),
        sa.Column("hash", sa.String(64), nullable=False),
        sa.UniqueConstraint("event_id"),
        sa.UniqueConstraint("hash"),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_events_ts", "events", ["ts"])
    op.create_index("ix_events_type_seq", "events", ["event_type", "seq"])
    op.create_index("ix_events_entity", "events", ["entity_type", "entity_id"])
    op.create_index("ix_events_intent", "events", ["intent_id", "phase"])

    op.create_table(
        "orders",
        sa.Column("client_order_id", sa.String(40), primary_key=True),
        sa.Column("mode", sa.String(10), nullable=False),
        sa.Column("broker_order_id", sa.String(64), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("instrument_key", sa.String(80), nullable=False),
        sa.Column("side", sa.String(4), nullable=False),
        sa.Column("order_type", sa.String(16), nullable=False),
        sa.Column("time_in_force", sa.String(4), nullable=False),
        sa.Column("product", sa.String(8), nullable=False),
        sa.Column("quantity", DEC, nullable=False),
        sa.Column("limit_price", DEC, nullable=True),
        sa.Column("stop_price", DEC, nullable=True),
        sa.Column("filled_quantity", DEC, nullable=False),
        sa.Column("avg_fill_price", DEC, nullable=True),
        sa.Column("strategy_id", sa.String(64), nullable=False),
        sa.Column("strategy_version", sa.String(64), nullable=False),
        sa.Column("signal_id", sa.String(26), nullable=True),
        sa.Column("parent_client_order_id", sa.String(40), nullable=True),
        sa.Column("reject_reason", sa.Text, nullable=True),
        sa.Column("request_json", sa.Text, nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
    )
    op.create_index("ix_orders_status", "orders", ["status"])
    op.create_index("ix_orders_broker_order_id", "orders", ["broker_order_id"])
    op.create_index("ix_orders_instrument", "orders", ["instrument_key"])
    op.create_index("ix_orders_parent", "orders", ["parent_client_order_id"])
    op.create_index("ix_orders_strategy", "orders", ["strategy_id"])

    op.create_table(
        "fills",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("broker", sa.String(32), nullable=False),
        sa.Column("fill_id", sa.String(64), nullable=False),
        sa.Column("client_order_id", sa.String(40), nullable=True),
        sa.Column("broker_order_id", sa.String(64), nullable=True),
        sa.Column("instrument_key", sa.String(80), nullable=False),
        sa.Column("side", sa.String(4), nullable=False),
        sa.Column("quantity", DEC, nullable=False),
        sa.Column("price", DEC, nullable=False),
        sa.Column("fees_amount", DEC, nullable=True),
        sa.Column("fees_currency", sa.String(10), nullable=True),
        sa.Column("fee_breakdown_json", sa.Text, nullable=False),
        sa.Column("liquidity", sa.String(8), nullable=True),
        sa.Column("exchange_ts", TS, nullable=False),
        sa.Column("receive_ts", TS, nullable=False),
        sa.Column("recorded_at", TS, nullable=False),
        sa.UniqueConstraint("broker", "fill_id", name="uq_fills_broker_fill"),
    )
    op.create_index("ix_fills_client_order", "fills", ["client_order_id"])
    op.create_index("ix_fills_instrument", "fills", ["instrument_key"])
    op.create_index("ix_fills_exchange_ts", "fills", ["exchange_ts"])

    op.create_table(
        "positions_snapshots",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("snapshot_id", sa.String(26), nullable=False),
        sa.Column("ts", TS, nullable=False),
        sa.Column("broker", sa.String(32), nullable=False),
        sa.Column("account_id", sa.String(64), nullable=False),
        sa.Column("instrument_key", sa.String(80), nullable=False),
        sa.Column("quantity", DEC, nullable=False),
        sa.Column("avg_price", DEC, nullable=False),
        sa.Column("mark_price", DEC, nullable=True),
        sa.Column("currency", sa.String(10), nullable=False),
        sa.Column("unrealized_pnl", DEC, nullable=True),
        sa.Column("realized_pnl", DEC, nullable=True),
        sa.Column("product", sa.String(8), nullable=False),
    )
    op.create_index("ix_possnap_snapshot", "positions_snapshots", ["snapshot_id"])
    op.create_index("ix_possnap_ts", "positions_snapshots", ["ts"])
    op.create_index("ix_possnap_instrument", "positions_snapshots", ["instrument_key"])

    op.create_table(
        "trades",
        sa.Column("trade_id", sa.String(26), primary_key=True),
        sa.Column("strategy_id", sa.String(64), nullable=False),
        sa.Column("strategy_version", sa.String(64), nullable=False),
        sa.Column("parameters_hash", sa.String(64), nullable=True),
        sa.Column("instrument_key", sa.String(80), nullable=False),
        sa.Column("market", sa.String(12), nullable=False),
        sa.Column("regime_label", sa.String(40), nullable=True),
        sa.Column("side", sa.String(4), nullable=False),
        sa.Column("quantity", DEC, nullable=False),
        sa.Column("signal_ts", TS, nullable=False),
        sa.Column("order_ts", TS, nullable=False),
        sa.Column("entry_fill_ts", TS, nullable=False),
        sa.Column("closed_at", TS, nullable=False),
        sa.Column("expected_entry_price", DEC, nullable=True),
        sa.Column("actual_entry_price", DEC, nullable=False),
        sa.Column("exit_price", DEC, nullable=False),
        sa.Column("slippage", DEC, nullable=True),
        sa.Column("costs", DEC, nullable=False),
        sa.Column("mae", DEC, nullable=True),
        sa.Column("mfe", DEC, nullable=True),
        sa.Column("holding_seconds", sa.Integer, nullable=False),
        sa.Column("ai_verdict", sa.String(16), nullable=True),
        sa.Column("ai_thesis", sa.Text, nullable=True),
        sa.Column("exit_reason", sa.String(40), nullable=False),
        sa.Column("instrument_currency", sa.String(10), nullable=False),
        sa.Column("base_currency", sa.String(10), nullable=False),
        sa.Column("pnl_instrument", DEC, nullable=False),
        sa.Column("pnl_base", DEC, nullable=False),
    )
    op.create_index("ix_trades_strategy", "trades", ["strategy_id", "strategy_version"])
    op.create_index("ix_trades_closed_at", "trades", ["closed_at"])
    op.create_index("ix_trades_instrument", "trades", ["instrument_key"])
    op.create_index("ix_trades_regime", "trades", ["market", "regime_label"])

    _create_append_only_guards()


def _create_append_only_guards() -> None:
    """The events table is append-only: the database itself refuses UPDATE and DELETE."""
    dialect = op.get_bind().dialect.name
    if dialect == "sqlite":
        op.execute(
            "CREATE TRIGGER events_no_update BEFORE UPDATE ON events "
            "BEGIN SELECT RAISE(ABORT, 'events is append-only'); END"
        )
        op.execute(
            "CREATE TRIGGER events_no_delete BEFORE DELETE ON events "
            "BEGIN SELECT RAISE(ABORT, 'events is append-only'); END"
        )
    elif dialect == "postgresql":
        op.execute(
            "CREATE FUNCTION events_append_only() RETURNS trigger AS $$ "
            "BEGIN RAISE EXCEPTION 'events is append-only'; END; $$ LANGUAGE plpgsql"
        )
        op.execute(
            "CREATE TRIGGER events_no_change BEFORE UPDATE OR DELETE ON events "
            "FOR EACH ROW EXECUTE FUNCTION events_append_only()"
        )
    else:
        raise NotImplementedError(f"append-only guard not implemented for {dialect}")


def downgrade() -> None:
    dialect = op.get_bind().dialect.name
    if dialect == "sqlite":
        op.execute("DROP TRIGGER IF EXISTS events_no_update")
        op.execute("DROP TRIGGER IF EXISTS events_no_delete")
    elif dialect == "postgresql":
        op.execute("DROP TRIGGER IF EXISTS events_no_change ON events")
        op.execute("DROP FUNCTION IF EXISTS events_append_only()")
    for table in ("trades", "positions_snapshots", "fills", "orders", "events", "meta"):
        op.drop_table(table)
