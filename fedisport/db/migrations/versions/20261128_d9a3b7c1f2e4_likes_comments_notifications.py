"""likes, comments, notifications

Revision ID: d9a3b7c1f2e4
Revises: c6f1a9d2e8b3
Create Date: 2026-11-28 15:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d9a3b7c1f2e4"
down_revision: str | None = "c6f1a9d2e8b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _fk(table: str, ondelete: str = "CASCADE", nullable: bool = False):
    return sa.Column(
        f"{table.rstrip('s')}_id" if table != "activities" else "activity_id",
        sa.BigInteger(),
        sa.ForeignKey(f"{table}.id", ondelete=ondelete),
        nullable=nullable,
    )


def _created():
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
    )


def upgrade() -> None:
    op.create_table(
        "likes",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        _fk("activities"),
        _fk("actors"),
        sa.Column("ap_id", sa.Text(), unique=True),
        _created(),
        sa.UniqueConstraint("activity_id", "actor_id", name="likes_once"),
    )
    op.create_table(
        "comments",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        _fk("activities"),
        sa.Column(
            "author_id",
            sa.BigInteger(),
            sa.ForeignKey("actors.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "in_reply_to_id", sa.BigInteger(), sa.ForeignKey("comments.id", ondelete="SET NULL")
        ),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("ap_id", sa.Text(), unique=True),
        _created(),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
    )
    op.create_index("comments_activity_time", "comments", ["activity_id", "created_at"])
    op.create_table(
        "notifications",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "user_id",
            sa.BigInteger(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.Text(), nullable=False),
        _fk("actors"),
        _fk("activities", nullable=True),
        sa.Column("comment_id", sa.BigInteger(), sa.ForeignKey("comments.id", ondelete="CASCADE")),
        _created(),
        sa.Column("read_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "kind IN ('follow', 'follow_accepted', 'like', 'comment', 'reply')", name="kind_valid"
        ),
    )
    op.create_index("notifications_user_unread", "notifications", ["user_id", "read_at"])


def downgrade() -> None:
    op.drop_table("notifications")
    op.drop_table("comments")
    op.drop_table("likes")
