"""alpine skiing: a sport of its own, apart from cross-country

Revision ID: e9a1c3d5f7b2
Revises: d7f9b1c3e5a8
Create Date: 2026-12-30 12:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "e9a1c3d5f7b2"
down_revision: str | None = "d7f9b1c3e5a8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SPORTS_OLD = ("run", "ride", "swim", "walk", "hike", "ski", "strength", "yoga", "other")
SPORTS_NEW = ("run", "ride", "swim", "walk", "hike", "ski", "alpine_ski", "strength", "yoga",
              "other")  # fmt: skip


def _sports(sports) -> None:
    op.drop_constraint("sport_valid", "activities", type_="check")
    op.create_check_constraint(
        "sport_valid", "activities", "sport IN (" + ", ".join(f"'{s}'" for s in sports) + ")"
    )


def upgrade() -> None:
    _sports(SPORTS_NEW)


def downgrade() -> None:
    op.execute("UPDATE activities SET sport = 'ski' WHERE sport = 'alpine_ski'")
    _sports(SPORTS_OLD)
