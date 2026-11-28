"""remote likes

Revision ID: c9e5a1b3d7f2
Revises: b8d4f0a2c6e1
Create Date: 2026-11-30 10:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c9e5a1b3d7f2"
down_revision: str | None = "b8d4f0a2c6e1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # likes from people here on workouts elsewhere (the like itself lives on their server)
    op.create_table(
        "remote_likes",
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
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("remote_activity_id", "user_id", name="remote_likes_once"),
    )


def downgrade() -> None:
    op.drop_table("remote_likes")
