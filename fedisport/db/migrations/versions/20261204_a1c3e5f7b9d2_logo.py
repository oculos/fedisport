"""logo

Revision ID: a1c3e5f7b9d2
Revises: f9b5d7e3a2c4
Create Date: 2026-12-04 09:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a1c3e5f7b9d2"
down_revision: str | None = "f9b5d7e3a2c4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("instance_settings", sa.Column("logo_version", sa.Integer, nullable=False,
                                                 server_default="0"))  # fmt: skip


def downgrade() -> None:
    op.drop_column("instance_settings", "logo_version")
