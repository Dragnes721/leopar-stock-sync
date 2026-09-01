"""create ideasoft_push_outbox for failed IdeaSoft stock pushes

Revision ID: 004
Revises: 003
Create Date: 2026-08-31

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "004"
down_revision: Union[str, None] = "003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "ideasoft_push_outbox",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("variant_code", sa.String(length=50), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=False),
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
    op.create_index(
        "ix_ideasoft_push_outbox_variant_code",
        "ideasoft_push_outbox",
        ["variant_code"],
        unique=True,
    )
    op.create_index(
        "ix_ideasoft_push_outbox_next_retry_at",
        "ideasoft_push_outbox",
        ["next_retry_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_ideasoft_push_outbox_next_retry_at",
        table_name="ideasoft_push_outbox",
    )
    op.drop_index(
        "ix_ideasoft_push_outbox_variant_code",
        table_name="ideasoft_push_outbox",
    )
    op.drop_table("ideasoft_push_outbox")
