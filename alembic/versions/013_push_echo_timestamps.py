"""variants.ticimax_pushed_at / trendyol_pushed_at for pull echo cooldown

Revision ID: 013
Revises: 012
Create Date: 2026-12-21
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "013"
down_revision: Union[str, None] = "012"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "variants",
        sa.Column("ticimax_pushed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "variants",
        sa.Column("trendyol_pushed_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("variants", "trendyol_pushed_at")
    op.drop_column("variants", "ticimax_pushed_at")
