"""create products and variants tables

Revision ID: 002
Revises: 001
Create Date: 2026-08-31

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "002"
down_revision: Union[str, None] = "001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "oauth_tokens",
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    )

    op.create_table(
        "products",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("stock_code", sa.String(length=50), nullable=False),
        sa.Column("name", sa.String(length=500), nullable=False),
        sa.Column("brand", sa.String(length=255), nullable=False),
        sa.Column("main_category", sa.String(length=255), nullable=False),
        sa.Column("tax_rate", sa.Integer(), nullable=False),
        sa.Column("base_price", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_products_stock_code", "products", ["stock_code"], unique=True)

    op.create_table(
        "variants",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("product_id", sa.Integer(), nullable=False),
        sa.Column("variant_code", sa.String(length=50), nullable=False),
        sa.Column("barcode", sa.String(length=50), nullable=False),
        sa.Column("size", sa.String(length=50), nullable=False),
        sa.Column("color", sa.String(length=100), nullable=False),
        sa.Column("stock_amount", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["product_id"], ["products.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_variants_product_id", "variants", ["product_id"], unique=False)
    op.create_index("ix_variants_variant_code", "variants", ["variant_code"], unique=True)
    op.create_index("ix_variants_barcode", "variants", ["barcode"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_variants_barcode", table_name="variants")
    op.drop_index("ix_variants_variant_code", table_name="variants")
    op.drop_index("ix_variants_product_id", table_name="variants")
    op.drop_table("variants")

    op.drop_index("ix_products_stock_code", table_name="products")
    op.drop_table("products")

    op.drop_column("oauth_tokens", "created_at")
