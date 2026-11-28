"""activity laps

Revision ID: e5a91c07b3d2
Revises: 3b338bc4845a
Create Date: 2026-11-24 18:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e5a91c07b3d2"
down_revision: str | None = "3b338bc4845a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # NULL = not read yet (the backfill job fills these from the stored originals);
    # [] = read, no laps
    op.add_column("activities", sa.Column("laps", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("activities", "laps")
