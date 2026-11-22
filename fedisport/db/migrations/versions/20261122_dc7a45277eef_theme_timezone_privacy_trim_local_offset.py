"""theme timezone privacy trim local offset

Revision ID: dc7a45277eef
Revises: 8130d2b377b5
Create Date: 2026-11-22 12:32:22.418707
"""

from collections.abc import Sequence

import geoalchemy2
import sqlalchemy as sa
from alembic import op

revision: str = "dc7a45277eef"
down_revision: str | None = "8130d2b377b5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("activities", sa.Column("utc_offset_min", sa.SmallInteger(), nullable=True))
    op.add_column("users", sa.Column("theme", sa.Text(), server_default="auto", nullable=False))
    op.add_column("users", sa.Column("timezone", sa.Text(), server_default="UTC", nullable=False))
    op.add_column(
        "users", sa.Column("privacy_trim_m", sa.Float(), server_default="0", nullable=False)
    )
    # autogenerate does not detect CHECK constraints
    op.create_check_constraint("theme_valid", "users", "theme IN ('auto', 'light', 'dark')")
    op.create_check_constraint("privacy_trim_range", "users", "privacy_trim_m BETWEEN 0 AND 2000")


def downgrade() -> None:
    op.drop_constraint("privacy_trim_range", "users", type_="check")
    op.drop_constraint("theme_valid", "users", type_="check")
    op.drop_column("users", "privacy_trim_m")
    op.drop_column("users", "timezone")
    op.drop_column("users", "theme")
    op.drop_column("activities", "utc_offset_min")
