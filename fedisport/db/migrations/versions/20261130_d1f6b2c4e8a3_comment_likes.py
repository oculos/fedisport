"""comment likes

Revision ID: d1f6b2c4e8a3
Revises: c9e5a1b3d7f2
Create Date: 2026-11-30 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d1f6b2c4e8a3"
down_revision: str | None = "c9e5a1b3d7f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD = "kind IN ('follow', 'follow_accepted', 'like', 'comment', 'reply')"
NEW = "kind IN ('follow', 'follow_accepted', 'like', 'comment', 'reply', 'comment_like')"


def upgrade() -> None:
    op.create_table(
        "comment_likes",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "comment_id",
            sa.BigInteger(),
            sa.ForeignKey("comments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "actor_id",
            sa.BigInteger(),
            sa.ForeignKey("actors.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("ap_id", sa.Text(), unique=True),  # the Like, sent or received
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("comment_id", "actor_id", name="comment_likes_once"),
    )
    op.drop_constraint("kind_valid", "notifications", type_="check")
    op.create_check_constraint("kind_valid", "notifications", NEW)


def downgrade() -> None:
    op.execute("DELETE FROM notifications WHERE kind = 'comment_like'")
    op.drop_constraint("kind_valid", "notifications", type_="check")
    op.create_check_constraint("kind_valid", "notifications", OLD)
    op.drop_table("comment_likes")
