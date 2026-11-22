"""routes carry time: LINESTRING M (M = seconds since the start)

Existing rows get M = 0; run `fedisport reprocess` afterwards to fill real timing
from the stored originals.

Revision ID: b7e4d1c9a2f0
Revises: dc7a45277eef
Create Date: 2026-11-22 15:10:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "b7e4d1c9a2f0"
down_revision: str | None = "dc7a45277eef"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    for col in ("route", "route_public"):
        op.execute(
            f"ALTER TABLE activities ALTER COLUMN {col} "
            f"TYPE geometry(LINESTRINGM, 4326) USING ST_Force3DM({col})"
        )


def downgrade() -> None:
    for col in ("route", "route_public"):
        op.execute(
            f"ALTER TABLE activities ALTER COLUMN {col} "
            f"TYPE geometry(LINESTRING, 4326) USING ST_Force2D({col})"
        )
