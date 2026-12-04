"""users.show_temperature: whether their activities show the recorded temperature

Revision ID: d0f2b4c6e8a1
Revises: c9e1a3b5d7f0
Create Date: 2026-12-04 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d0f2b4c6e8a1"
down_revision: str | None = "c9e1a3b5d7f0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("show_temperature", sa.Boolean, nullable=False,
                                     server_default="true"))  # fmt: skip


def downgrade() -> None:
    op.drop_column("users", "show_temperature")
