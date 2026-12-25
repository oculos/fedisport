"""years in review made public

Revision ID: a3c5e7f9b1d4
Revises: f2b4d6e8a0c3
Create Date: 2026-12-26 10:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision: str = "a3c5e7f9b1d4"
down_revision: str | None = "f2b4d6e8a0c3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("public_years", ARRAY(sa.SmallInteger), nullable=False,
                                     server_default="{}"))  # fmt: skip


def downgrade() -> None:
    op.drop_column("users", "public_years")
