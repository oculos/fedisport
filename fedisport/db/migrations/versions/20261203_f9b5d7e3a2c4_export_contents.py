"""export contents

Revision ID: f9b5d7e3a2c4
Revises: e8a4c6d2f1b3
Create Date: 2026-12-03 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "f9b5d7e3a2c4"
down_revision: str | None = "e8a4c6d2f1b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("exports", sa.Column("contents", JSONB))


def downgrade() -> None:
    op.drop_column("exports", "contents")
