"""notification choices: what goes to devices, and three new kinds

Revision ID: d7f9b1c3e5a8
Revises: c5e7a9b1d3f6
Create Date: 2026-12-29 18:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "d7f9b1c3e5a8"
down_revision: str | None = "c5e7a9b1d3f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KINDS_OLD = ("follow", "follow_accepted", "like", "comment", "reply", "comment_like",
             "garmin_key", "moved", "report", "connector")  # fmt: skip
KINDS_NEW = (*KINDS_OLD, "follow_request", "activity", "own_activity")


def _kinds(kinds) -> None:
    op.drop_constraint("kind_valid", "notifications", type_="check")
    op.create_check_constraint(
        "kind_valid", "notifications", "kind IN (" + ", ".join(f"'{k}'" for k in kinds) + ")"
    )


def upgrade() -> None:
    _kinds(KINDS_NEW)
    op.add_column("users", sa.Column("push_prefs", postgresql.JSONB))


def downgrade() -> None:
    op.drop_column("users", "push_prefs")
    op.execute("DELETE FROM notifications WHERE kind IN ('follow_request', 'activity', "
               "'own_activity')")  # fmt: skip
    _kinds(KINDS_OLD)
