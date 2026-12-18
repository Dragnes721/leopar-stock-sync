"""variant list/sale price + ecommerce outbox status for dead-letter

Revision ID: 010
Revises: 009
Create Date: 2026-12-16
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "010"
down_revision: Union[str, None] = "009"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "variants",
        sa.Column("list_price", sa.Numeric(12, 2), nullable=True),
    )
    op.add_column(
        "variants",
        sa.Column("sale_price", sa.Numeric(12, 2), nullable=True),
    )
    op.add_column(
        "ecommerce_push_outbox",
        sa.Column(
            "status",
            sa.String(length=20),
            nullable=False,
            server_default="pending",
        ),
    )
    op.create_index(
        "ix_ecommerce_push_outbox_status_retry",
        "ecommerce_push_outbox",
        ["status", "next_retry_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_ecommerce_push_outbox_status_retry",
        table_name="ecommerce_push_outbox",
    )
    op.drop_column("ecommerce_push_outbox", "status")
    op.drop_column("variants", "sale_price")
    op.drop_column("variants", "list_price")
