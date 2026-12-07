"""boosts (who boosted an activity) and activities.edited_at (the Note's `updated`)

Revision ID: e1a3c5d7f9b2
Revises: d0f2b4c6e8a1
Create Date: 2026-12-06 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e1a3c5d7f9b2"
down_revision: str | None = "d0f2b4c6e8a1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("activities", sa.Column("edited_at", sa.DateTime(timezone=True)))
    op.create_table(
        "boosts",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("activity_id", sa.BigInteger,
                  sa.ForeignKey("activities.id", ondelete="CASCADE"), nullable=False),
        sa.Column("actor_id", sa.BigInteger,
                  sa.ForeignKey("actors.id", ondelete="CASCADE"), nullable=False),
        sa.Column("ap_id", sa.Text, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                  nullable=False),
        sa.UniqueConstraint("activity_id", "actor_id", name="boosts_once"),
    )  # fmt: skip


def downgrade() -> None:
    op.drop_table("boosts")
    op.drop_column("activities", "edited_at")
