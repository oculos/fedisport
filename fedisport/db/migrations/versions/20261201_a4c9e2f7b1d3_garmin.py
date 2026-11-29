"""garmin

Revision ID: a4c9e2f7b1d3
Revises: f3b8d4e6a1c5
Create Date: 2026-12-01 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "a4c9e2f7b1d3"
down_revision: str | None = "f3b8d4e6a1c5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KINDS = ("follow", "follow_accepted", "like", "comment", "reply", "comment_like")
STATES = ("new", "matched", "missing", "saving", "saved", "skipped", "failed")


def _in(col: str, values) -> str:
    return f"{col} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.create_table(
        "garmin_links",
        sa.Column(
            "user_id",
            sa.BigInteger(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),  # fmt: skip
        sa.Column("encrypted_key", sa.Text(), nullable=False),
        sa.Column("encrypted_token", sa.Text()),
        sa.Column("token_expires_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.Text(), nullable=False, server_default="ok"),
        sa.Column("since", sa.DateTime(timezone=True), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True)),
        sa.Column("surveyed_at", sa.DateTime(timezone=True)),
        sa.Column("last_error", sa.Text()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),  # fmt: skip
        sa.CheckConstraint(_in("status", ("ok", "rejected")), name="status_valid"),
    )
    op.create_table(
        "garmin_activities",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "user_id",
            sa.BigInteger(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),  # fmt: skip
        sa.Column("garmin_id", sa.BigInteger(), nullable=False),
        sa.Column("start_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("kind", sa.Text()),
        sa.Column("name", sa.Text()),
        sa.Column("distance_m", sa.Float()),
        sa.Column("duration_s", sa.Float()),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column(
            "activity_id", sa.BigInteger(), sa.ForeignKey("activities.id", ondelete="SET NULL")
        ),  # fmt: skip
        sa.Column(
            "source_file_id", sa.BigInteger(), sa.ForeignKey("source_files.id", ondelete="SET NULL")
        ),  # fmt: skip
        sa.Column("meta", JSONB()),
        sa.Column("error", sa.Text()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),  # fmt: skip
        sa.UniqueConstraint("user_id", "garmin_id", name="garmin_activities_once"),
        sa.CheckConstraint(_in("state", STATES), name="state_valid"),
    )
    op.create_index("garmin_activities_user_state", "garmin_activities", ["user_id", "state"])
    op.drop_constraint("kind_valid", "notifications", type_="check")
    op.create_check_constraint("kind_valid", "notifications", _in("kind", (*KINDS, "garmin_key")))


def downgrade() -> None:
    op.execute("DELETE FROM notifications WHERE kind = 'garmin_key'")
    op.drop_constraint("kind_valid", "notifications", type_="check")
    op.create_check_constraint("kind_valid", "notifications", _in("kind", KINDS))
    op.drop_table("garmin_activities")
    op.drop_table("garmin_links")
