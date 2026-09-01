"""add variants.ideasoft_stock_amount for inbound delta sync

Revision ID: 003
Revises: 002
Create Date: 2026-08-31

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "003"
down_revision: Union[str, None] = "002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "variants",
        sa.Column("ideasoft_stock_amount", sa.Integer(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("variants", "ideasoft_stock_amount")
