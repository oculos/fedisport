"""account moves

Revision ID: d7f3b5c1e9a2
Revises: c6e2a4b9d3f7
Create Date: 2026-12-02 09:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision: str = "d7f3b5c1e9a2"
down_revision: str | None = "c6e2a4b9d3f7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KINDS = ("follow", "follow_accepted", "like", "comment", "reply", "comment_like", "garmin_key")


def _in(values) -> str:
    return f"kind IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.add_column("users", sa.Column("also_known_as", ARRAY(sa.Text()), nullable=False,
                                     server_default="{}"))  # fmt: skip
    op.add_column("users", sa.Column("moved_to", sa.Text()))
    op.add_column("users", sa.Column("moved_at", sa.DateTime(timezone=True)))
    op.drop_constraint("kind_valid", "notifications", type_="check")
    op.create_check_constraint("kind_valid", "notifications", _in((*KINDS, "moved")))


def downgrade() -> None:
    op.execute("DELETE FROM notifications WHERE kind = 'moved'")
    op.drop_constraint("kind_valid", "notifications", type_="check")
    op.create_check_constraint("kind_valid", "notifications", _in(KINDS))
    for col in ("moved_at", "moved_to", "also_known_as"):
        op.drop_column("users", col)
