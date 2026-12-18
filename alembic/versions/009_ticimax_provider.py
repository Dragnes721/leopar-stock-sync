"""Ticimax stock baseline columns + barcode ecommerce outbox

Revision ID: 009
Revises: 008
Create Date: 2026-12-16

Do NOT copy ideasoft_stock_amount into ticimax_stock_amount.
New Ticimax columns start NULL until first stock_pull baseline.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "009"
down_revision: Union[str, None] = "008"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "variants",
        sa.Column("ticimax_stock_amount", sa.Integer(), nullable=True),
    )
    op.add_column(
        "variants",
        sa.Column("ticimax_variation_id", sa.Integer(), nullable=True),
    )
    op.create_index(
        "ix_variants_ticimax_variation_id",
        "variants",
        ["ticimax_variation_id"],
        unique=False,
    )

    op.add_column(
        "products",
        sa.Column("ticimax_product_card_id", sa.Integer(), nullable=True),
    )
    op.create_index(
        "ix_products_ticimax_product_card_id",
        "products",
        ["ticimax_product_card_id"],
        unique=True,
    )

    op.create_table(
        "ecommerce_push_outbox",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("barcode", sa.String(length=50), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_ecommerce_push_outbox_barcode",
        "ecommerce_push_outbox",
        ["barcode"],
        unique=True,
    )
    op.create_index(
        "ix_ecommerce_push_outbox_next_retry_at",
        "ecommerce_push_outbox",
        ["next_retry_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_ecommerce_push_outbox_next_retry_at",
        table_name="ecommerce_push_outbox",
    )
    op.drop_index(
        "ix_ecommerce_push_outbox_barcode",
        table_name="ecommerce_push_outbox",
    )
    op.drop_table("ecommerce_push_outbox")

    op.drop_index("ix_products_ticimax_product_card_id", table_name="products")
    op.drop_column("products", "ticimax_product_card_id")

    op.drop_index("ix_variants_ticimax_variation_id", table_name="variants")
    op.drop_column("variants", "ticimax_variation_id")
    op.drop_column("variants", "ticimax_stock_amount")
