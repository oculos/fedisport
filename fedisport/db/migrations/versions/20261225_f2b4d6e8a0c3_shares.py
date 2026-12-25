"""what an activity shares: map, photos or both

Revision ID: f2b4d6e8a0c3
Revises: e1a3c5d7f9b2
Create Date: 2026-12-25 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f2b4d6e8a0c3"
down_revision: str | None = "e1a3c5d7f9b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("activities", sa.Column("shares", sa.Text, nullable=False,
                                          server_default="both"))  # fmt: skip
    op.create_check_constraint("shares_valid", "activities",
                               "shares IN ('both', 'map', 'photos')")  # fmt: skip


def downgrade() -> None:
    op.drop_constraint("shares_valid", "activities", type_="check")
    op.drop_column("activities", "shares")
