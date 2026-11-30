"""reports, and remote accounts suspended

Revision ID: d4f6b8c0e2a5
Revises: c3e5a7b9d1f4
Create Date: 2026-12-05 09:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "d4f6b8c0e2a5"
down_revision: str | None = "c3e5a7b9d1f4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KINDS = ("follow", "follow_accepted", "like", "comment", "reply", "comment_like", "garmin_key",
         "moved")  # fmt: skip


def _in(values) -> str:
    return f"kind IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    op.add_column("actors", sa.Column("suspended_at", sa.DateTime(timezone=True)))
    op.create_table(
        "reports",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("source", sa.Text, nullable=False),
        sa.Column(
            "reporter_user_id",
            sa.BigInteger,
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            index=True,
        ),  # fmt: skip
        sa.Column(
            "reporter_actor_id", sa.BigInteger, sa.ForeignKey("actors.id", ondelete="SET NULL")
        ),  # fmt: skip
        sa.Column("origin_domain", sa.Text),
        sa.Column(
            "target_actor_id", sa.BigInteger, sa.ForeignKey("actors.id", ondelete="SET NULL")
        ),  # fmt: skip
        sa.Column("target_label", sa.Text, nullable=False),
        sa.Column("reason", sa.Text),
        sa.Column("items", JSONB, nullable=False, server_default="[]"),
        sa.Column("forward", sa.Boolean, nullable=False, server_default="false"),
        sa.Column("forwarded_at", sa.DateTime(timezone=True)),
        sa.Column("ap_id", sa.Text, unique=True),
        sa.Column("state", sa.Text, nullable=False, server_default="open"),
        sa.Column("resolution", sa.Text),
        sa.Column("resolved_by", sa.BigInteger, sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("resolved_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),  # fmt: skip
        sa.CheckConstraint("state IN ('open', 'resolved', 'dismissed')", name="state_valid"),
        sa.CheckConstraint("source IN ('local', 'remote')", name="source_valid"),
    )
    op.create_index("reports_state", "reports", ["state", "created_at"])
    op.drop_constraint("kind_valid", "notifications", type_="check")
    op.create_check_constraint("kind_valid", "notifications", _in((*KINDS, "report")))


def downgrade() -> None:
    op.execute("DELETE FROM notifications WHERE kind = 'report'")
    op.drop_constraint("kind_valid", "notifications", type_="check")
    op.create_check_constraint("kind_valid", "notifications", _in(KINDS))
    op.drop_table("reports")
    op.drop_column("actors", "suspended_at")
