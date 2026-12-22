"""Accounts (Task 9): every event, order and trade records the account it belongs to, and the basket it was part of.

Existing rows are attributed when that is certain: an order takes the adapter of its OMS bookkeeping row, and a trade takes
the single adapter of an installation that has only ever had one.  Events are never touched: the log is append-only and
hash-chained, so old events keep no account and new ones carry it.  With several adapters an old row stays unattributed (NULL), never
guessed.

Revision ID: 0006
Revises: 0005
"""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

_TABLES = ("events", "orders", "trades")


def upgrade() -> None:
    for table in _TABLES:
        op.add_column(table, sa.Column("account_id", sa.String(40), nullable=True))
        op.add_column(table, sa.Column("basket_id", sa.String(40), nullable=True))
        op.create_index(f"ix_{table}_account", table, ["account_id"])
    op.add_column("oms_orders", sa.Column("basket_id", sa.String(40), nullable=True))
    op.create_index("ix_oms_orders_basket", "oms_orders", ["basket_id"])
    bind = op.get_bind()
    bind.execute(
        sa.text(
            "UPDATE orders SET account_id = "
            "(SELECT adapter FROM oms_orders WHERE oms_orders.client_order_id = orders.client_order_id)"
        )
    )
    adapters = [r[0] for r in bind.execute(sa.text("SELECT DISTINCT adapter FROM oms_orders")).fetchall()]
    if len(adapters) == 1:  # one account has ever traded here: everything belongs to it
        for table in ("trades", "orders"):  # never events: they are immutable and hash-chained
            bind.execute(
                sa.text(f"UPDATE {table} SET account_id = :a WHERE account_id IS NULL"),  # noqa: S608  # nosec B608 - fixed names
                {"a": adapters[0]},
            )


def downgrade() -> None:
    op.drop_index("ix_oms_orders_basket", table_name="oms_orders")
    op.drop_column("oms_orders", "basket_id")
    for table in _TABLES:
        op.drop_index(f"ix_{table}_account", table_name=table)
        op.drop_column(table, "basket_id")
        op.drop_column(table, "account_id")
