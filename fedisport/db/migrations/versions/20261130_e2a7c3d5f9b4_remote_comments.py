"""remote comments

Revision ID: e2a7c3d5f9b4
Revises: d1f6b2c4e8a3
Create Date: 2026-11-30 14:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e2a7c3d5f9b4"
down_revision: str | None = "d1f6b2c4e8a3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # comments from people here on workouts elsewhere: the thread lives there, but the
    # comment is ours (served at its id, and likes or replies to it are for us)
    op.create_table(
        "remote_comments",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "remote_activity_id",
            sa.BigInteger(),
            sa.ForeignKey("remote_activities.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            sa.BigInteger(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("ap_id", sa.Text(), nullable=False, unique=True),
        sa.Column("in_reply_to", sa.Text(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
    )
    op.add_column(
        "notifications",
        sa.Column(
            "remote_activity_id",
            sa.BigInteger(),
            sa.ForeignKey("remote_activities.id", ondelete="CASCADE"),
        ),
    )


def downgrade() -> None:
    op.drop_column("notifications", "remote_activity_id")
    op.drop_table("remote_comments")
