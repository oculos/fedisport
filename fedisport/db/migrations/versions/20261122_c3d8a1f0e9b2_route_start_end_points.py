"""route start/end points as stored generated columns (fast privacy suggestions)

Revision ID: c3d8a1f0e9b2
Revises: 53c95585f86a
Create Date: 2026-11-22 17:20:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "c3d8a1f0e9b2"
down_revision: str | None = "53c95585f86a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE activities "
        "ADD COLUMN start_point geometry(POINT, 4326) "
        "GENERATED ALWAYS AS (ST_Force2D(ST_StartPoint(route))) STORED, "
        "ADD COLUMN end_point geometry(POINT, 4326) "
        "GENERATED ALWAYS AS (ST_Force2D(ST_EndPoint(route))) STORED"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE activities DROP COLUMN start_point, DROP COLUMN end_point")
