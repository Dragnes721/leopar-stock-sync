"""variants.ticimax_pushed_at / trendyol_pushed_at for pull echo cooldown

Revision ID: 013
Revises: 012
Create Date: 2026-12-21
"""

from typing import Sequence, Union

from alembic import op

revision: str = "013"
down_revision: Union[str, None] = "012"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE variants "
        "ADD COLUMN IF NOT EXISTS ticimax_pushed_at TIMESTAMPTZ"
    )
    op.execute(
        "ALTER TABLE variants "
        "ADD COLUMN IF NOT EXISTS trendyol_pushed_at TIMESTAMPTZ"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE variants DROP COLUMN IF EXISTS trendyol_pushed_at")
    op.execute("ALTER TABLE variants DROP COLUMN IF EXISTS ticimax_pushed_at")
