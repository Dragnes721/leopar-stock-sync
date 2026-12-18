"""ensure variants.color for label color display

Revision ID: 011
Revises: 010
Create Date: 2026-12-16

Column already exists from 002 (String(100) NOT NULL) on normal installs.
This migration is idempotent for older/partial databases.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect

revision: str = "011"
down_revision: Union[str, None] = "010"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    columns = {col["name"] for col in inspect(bind).get_columns("variants")}
    if "color" not in columns:
        op.add_column(
            "variants",
            sa.Column("color", sa.String(length=64), nullable=True),
        )


def downgrade() -> None:
    # Do not drop color: it is part of the original variants schema (002)
    # and may hold production data.
    pass
