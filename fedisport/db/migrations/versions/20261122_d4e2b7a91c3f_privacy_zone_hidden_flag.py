"""privacy zones can be left visible ("Don't hide") instead of hidden

Revision ID: d4e2b7a91c3f
Revises: c3d8a1f0e9b2
Create Date: 2026-11-22 18:05:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d4e2b7a91c3f"
down_revision: str | None = "c3d8a1f0e9b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "privacy_zones",
        sa.Column("hidden", sa.Boolean(), server_default=sa.text("true"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("privacy_zones", "hidden")
