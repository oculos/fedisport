"""blocks and mutes, per person

Revision ID: f6b8d0e2a4c7
Revises: e5a7c9d1f3b6
Create Date: 2026-12-06 09:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f6b8d0e2a4c7"
down_revision: str | None = "e5a7c9d1f3b6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "user_blocks",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column(
            "user_id", sa.BigInteger, sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),  # fmt: skip
        sa.Column(
            "actor_id",
            sa.BigInteger,
            sa.ForeignKey("actors.id", ondelete="CASCADE"),
            nullable=False,
        ),  # fmt: skip
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),  # fmt: skip
        sa.UniqueConstraint("user_id", "actor_id", name="user_blocks_once"),
        sa.CheckConstraint("kind IN ('block', 'mute')", name="kind_valid"),
    )
    op.create_index("user_blocks_actor", "user_blocks", ["actor_id", "kind"])


def downgrade() -> None:
    op.drop_table("user_blocks")
