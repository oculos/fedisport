"""comment audience

Revision ID: f3b8d4e6a1c5
Revises: e2a7c3d5f9b4
Create Date: 2026-12-01 09:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision: str = "f3b8d4e6a1c5"
down_revision: str | None = "e2a7c3d5f9b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # a followers-only or mentions-only reply from elsewhere: whom it was addressed to
    # (NULL: public). Existing rows are filled by `fedisport comment-audience`.
    op.add_column("comments", sa.Column("audience", ARRAY(sa.Text()), nullable=True))


def downgrade() -> None:
    op.drop_column("comments", "audience")
