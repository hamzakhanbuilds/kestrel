"""OMS bookkeeping: order metadata, net positions and protective stops.

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import op

DEC = sa.String(64)  # DEC: exact decimals stored as canonical text
TS = sa.DateTime(timezone=True)  # TS

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "oms_orders",
        sa.Column("client_order_id", sa.String(40), primary_key=True),
        sa.Column("adapter", sa.String(40), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("parent_id", sa.String(40), nullable=True),
        sa.Column("instrument_key", sa.String(80), nullable=False),
        sa.Column("strategy_id", sa.String(80), nullable=False),
        sa.Column("decision_id", sa.String(40), nullable=True),
        sa.Column("stop_price", DEC, nullable=True),
        sa.Column("target_price", DEC, nullable=True),
        sa.Column("risk_amount", DEC, nullable=True),
        sa.Column("freeze_quantity", DEC, nullable=True),
        sa.Column("group_id", sa.String(40), nullable=True),
        sa.Column("created_at", TS, nullable=False),
    )
    op.create_index("ix_oms_orders_parent", "oms_orders", ["parent_id"])
    op.create_table(
        "oms_positions",
        sa.Column("adapter", sa.String(40), primary_key=True),
        sa.Column("instrument_key", sa.String(80), primary_key=True),
        sa.Column("quantity", DEC, nullable=False),
        sa.Column("avg_price", DEC, nullable=False),
        sa.Column("strategy_id", sa.String(80), nullable=False),
        sa.Column("product", sa.String(12), nullable=False),
        sa.Column("opened_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
    )
    op.create_table(
        "oms_protection",
        sa.Column("adapter", sa.String(40), primary_key=True),
        sa.Column("instrument_key", sa.String(80), primary_key=True),
        sa.Column("protects", sa.String(4), nullable=False),
        sa.Column("stop_price", DEC, nullable=False),
        sa.Column("target_price", DEC, nullable=True),
        sa.Column("quantity", DEC, nullable=False),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("stop_cid", sa.String(40), nullable=True),
        sa.Column("target_cid", sa.String(40), nullable=True),
        sa.Column("strategy_id", sa.String(80), nullable=False),
        sa.Column("product", sa.String(12), nullable=False),
        sa.Column("policy", sa.Text, nullable=True),
        sa.Column("updated_at", TS, nullable=False),
    )


def downgrade() -> None:
    op.drop_table("oms_protection")
    op.drop_table("oms_positions")
    op.drop_index("ix_oms_orders_parent", table_name="oms_orders")
    op.drop_table("oms_orders")
