"""Expected (decision-time) prices on OMS orders and positions, so slippage can be measured on every trade.

Revision ID: 0004
Revises: 0003
"""

import sqlalchemy as sa
from alembic import op

DEC = sa.String(64)  # DEC: exact decimals stored as canonical text

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("oms_orders", sa.Column("expected_price", DEC, nullable=True))
    op.add_column("oms_positions", sa.Column("expected_price", DEC, nullable=True))


def downgrade() -> None:
    op.drop_column("oms_positions", "expected_price")
    op.drop_column("oms_orders", "expected_price")
