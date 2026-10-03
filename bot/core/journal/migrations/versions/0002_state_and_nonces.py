"""Component state (kv_state) and consumed approval-token nonces.

Revision ID: 0002
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "kv_state",
        sa.Column("key", sa.String(128), primary_key=True),
        sa.Column("value", sa.Text, nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
    )
    op.create_table(
        "approval_nonces",
        sa.Column("nonce", sa.String(64), primary_key=True),
        sa.Column("client_order_id", sa.String(40), nullable=False),
        sa.Column("expires_at", TS, nullable=False),
        sa.Column("consumed_at", TS, nullable=False),
    )
    op.create_index("ix_nonces_expires", "approval_nonces", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_nonces_expires", table_name="approval_nonces")
    op.drop_table("approval_nonces")
    op.drop_table("kv_state")
