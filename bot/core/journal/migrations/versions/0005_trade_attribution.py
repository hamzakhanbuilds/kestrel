"""Trade attribution (SPEC §7.1): the entry's signal data on OMS orders, and on positions the fees paid
to open them, the entry order and the price extremes since opening (MAE/MFE).

Revision ID: 0005
Revises: 0004
"""

import sqlalchemy as sa
from alembic import op

DEC = sa.String(64)  # DEC: exact decimals stored as canonical text

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("oms_orders", sa.Column("attribution", sa.Text(), nullable=True))
    op.add_column("oms_positions", sa.Column("entry_fees", DEC, nullable=True))
    op.add_column("oms_positions", sa.Column("entry_cid", sa.String(40), nullable=True))
    op.add_column("oms_positions", sa.Column("max_price", DEC, nullable=True))
    op.add_column("oms_positions", sa.Column("min_price", DEC, nullable=True))
    # the round trip so far: every closing fill adds here until the position is flat again
    for column in ("closed_qty", "entry_value", "exit_value", "realized_pnl", "exit_fees"):
        op.add_column("oms_positions", sa.Column(column, DEC, nullable=True))


def downgrade() -> None:
    for column in (
        "exit_fees", "realized_pnl", "exit_value", "entry_value", "closed_qty",
        "min_price", "max_price", "entry_cid", "entry_fees",
    ):  # fmt: skip
        op.drop_column("oms_positions", column)
    op.drop_column("oms_orders", "attribution")
