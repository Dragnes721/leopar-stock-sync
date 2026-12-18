"""stock_adjustments audit table (isolated from sale_events reports)

Revision ID: 012
Revises: 011
Create Date: 2026-12-16
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "012"
down_revision: Union[str, None] = "011"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "stock_adjustments",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("variant_id", sa.Integer(), nullable=False),
        sa.Column("barcode", sa.String(length=50), nullable=False),
        sa.Column("variant_code", sa.String(length=50), nullable=True),
        sa.Column("product_id", sa.Integer(), nullable=False),
        sa.Column("product_name", sa.String(length=500), nullable=False),
        sa.Column("size", sa.String(length=50), nullable=False, server_default=""),
        sa.Column("color", sa.String(length=100), nullable=False, server_default=""),
        sa.Column("old_stock", sa.Integer(), nullable=False),
        sa.Column("new_stock", sa.Integer(), nullable=False),
        sa.Column("delta", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_stock_adjustments_created_at",
        "stock_adjustments",
        ["created_at"],
    )
    op.create_index(
        "ix_stock_adjustments_variant_id",
        "stock_adjustments",
        ["variant_id"],
    )
    op.create_index(
        "ix_stock_adjustments_product_id",
        "stock_adjustments",
        ["product_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_stock_adjustments_product_id", table_name="stock_adjustments")
    op.drop_index("ix_stock_adjustments_variant_id", table_name="stock_adjustments")
    op.drop_index("ix_stock_adjustments_created_at", table_name="stock_adjustments")
    op.drop_table("stock_adjustments")
