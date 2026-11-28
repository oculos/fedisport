"""activity analysis and metrics

Revision ID: f7c2d4a8e1b9
Revises: e5a91c07b3d2
Create Date: 2026-11-24 20:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "f7c2d4a8e1b9"
down_revision: str | None = "e5a91c07b3d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "activity_analysis",
        sa.Column(
            "activity_id",
            sa.BigInteger(),
            sa.ForeignKey("activities.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("analyzer", sa.Text(), primary_key=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column(
            "computed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_table(
        "activity_metrics",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "activity_id",
            sa.BigInteger(),
            sa.ForeignKey("activities.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("analyzer", sa.Text(), nullable=False),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("value", sa.Float(), nullable=False),
        sa.Column("detail", postgresql.JSONB(), nullable=False, server_default="{}"),
    )
    op.create_index("ix_activity_metrics_activity_id", "activity_metrics", ["activity_id"])
    op.create_index("activity_metrics_key", "activity_metrics", ["analyzer", "key", "value"])


def downgrade() -> None:
    op.drop_table("activity_metrics")
    op.drop_table("activity_analysis")
