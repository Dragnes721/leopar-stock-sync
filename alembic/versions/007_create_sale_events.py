"""create sale_events ledger for store / site / Trendyol sales

Revision ID: 007
Revises: 006
Create Date: 2026-09-01

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "007"
down_revision: Union[str, None] = "006"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "sale_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("channel", sa.String(length=20), nullable=False),
        sa.Column("kind", sa.String(length=20), nullable=False),
        sa.Column("external_id", sa.String(length=120), nullable=False),
        sa.Column("order_ref", sa.String(length=80), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("barcode", sa.String(length=50), nullable=False),
        sa.Column("variant_code", sa.String(length=50), nullable=True),
        sa.Column("product_name", sa.String(length=500), nullable=False),
        sa.Column("size", sa.String(length=50), nullable=False, server_default=""),
        sa.Column("color", sa.String(length=100), nullable=False, server_default=""),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("unit_price", sa.Numeric(12, 2), nullable=False),
        sa.Column("line_total", sa.Numeric(12, 2), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_sale_events_channel_external",
        "sale_events",
        ["channel", "external_id"],
        unique=True,
    )
    op.create_index("ix_sale_events_occurred_at", "sale_events", ["occurred_at"])
    op.create_index(
        "ix_sale_events_channel_occurred",
        "sale_events",
        ["channel", "occurred_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_sale_events_channel_occurred", table_name="sale_events")
    op.drop_index("ix_sale_events_occurred_at", table_name="sale_events")
    op.drop_index("ix_sale_events_channel_external", table_name="sale_events")
    op.drop_table("sale_events")
