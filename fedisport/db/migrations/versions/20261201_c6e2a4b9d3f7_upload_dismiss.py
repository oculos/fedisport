"""dismissable upload notes

Revision ID: c6e2a4b9d3f7
Revises: b5d1f3a8c2e6
Create Date: 2026-12-01 17:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c6e2a4b9d3f7"
down_revision: str | None = "b5d1f3a8c2e6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("source_files", sa.Column("dismissed_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("source_files", "dismissed_at")
