"""activities.counts_for_records

Revision ID: a3d8e61f0c4b
Revises: f7c2d4a8e1b9
Create Date: 2026-11-27 20:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a3d8e61f0c4b"
down_revision: str | None = "f7c2d4a8e1b9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "activities",
        sa.Column("counts_for_records", sa.Boolean(), nullable=False, server_default=sa.true()),
    )


def downgrade() -> None:
    op.drop_column("activities", "counts_for_records")
