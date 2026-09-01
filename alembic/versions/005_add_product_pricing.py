"""add product discount_percent and tax_included for POS price display

Revision ID: 005
Revises: 004
Create Date: 2026-08-31

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "005"
down_revision: Union[str, None] = "004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "products",
        sa.Column("discount_percent", sa.Numeric(5, 2), nullable=True),
    )
    op.add_column(
        "products",
        sa.Column(
            "tax_included",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )


def downgrade() -> None:
    op.drop_column("products", "tax_included")
    op.drop_column("products", "discount_percent")
