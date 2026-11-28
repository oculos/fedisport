"""actors and follows

Revision ID: c6f1a9d2e8b3
Revises: a3d8e61f0c4b
Create Date: 2026-11-28 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c6f1a9d2e8b3"
down_revision: str | None = "a3d8e61f0c4b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "actors",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "user_id",
            sa.BigInteger(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            unique=True,
            nullable=True,
        ),
        sa.Column("uri", sa.Text(), nullable=False, unique=True),
        sa.Column("inbox", sa.Text(), nullable=False),
        sa.Column("shared_inbox", sa.Text()),
        sa.Column("username", sa.Text(), nullable=False),
        sa.Column("domain", sa.Text(), nullable=False),
        sa.Column("display_name", sa.Text()),
        sa.Column("public_key_pem", sa.Text()),
        sa.Column("software", sa.Text()),
        sa.Column("is_fedisport", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("data", postgresql.JSONB()),
        sa.Column("fetched_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_table(
        "follows",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "follower_id",
            sa.BigInteger(),
            sa.ForeignKey("actors.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "followed_id",
            sa.BigInteger(),
            sa.ForeignKey("actors.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("state", sa.Text(), nullable=False, server_default="pending"),
        sa.Column("ap_id", sa.Text(), unique=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("accepted_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("follower_id", "followed_id", name="follows_once"),
        sa.CheckConstraint("follower_id <> followed_id", name="follows_not_self"),
        sa.CheckConstraint("state IN ('pending', 'accepted')", name="state_valid"),
    )
    op.create_index("follows_followed_state", "follows", ["followed_id", "state"])
    op.create_index("follows_follower", "follows", ["follower_id"])


def downgrade() -> None:
    op.drop_table("follows")
    op.drop_table("actors")
