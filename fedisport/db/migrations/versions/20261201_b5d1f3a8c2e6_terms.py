"""terms and consent

Revision ID: b5d1f3a8c2e6
Revises: a4c9e2f7b1d3
Create Date: 2026-12-01 15:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b5d1f3a8c2e6"
down_revision: str | None = "a4c9e2f7b1d3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("instance_settings", sa.Column("terms", sa.Text()))
    op.add_column("instance_settings", sa.Column("terms_version", sa.Integer(),
                                                 nullable=False, server_default="1"))  # fmt: skip
    op.add_column("instance_settings", sa.Column("terms_updated_at", sa.DateTime(timezone=True)))
    # nobody has agreed yet: everyone is asked (and asked about heart rate) next visit
    op.add_column("users", sa.Column("terms_version", sa.Integer()))
    op.add_column("users", sa.Column("terms_accepted_at", sa.DateTime(timezone=True)))
    op.add_column("users", sa.Column("hr_consent", sa.Boolean()))


def downgrade() -> None:
    for col in ("hr_consent", "terms_accepted_at", "terms_version"):
        op.drop_column("users", col)
    for col in ("terms_updated_at", "terms_version", "terms"):
        op.drop_column("instance_settings", col)
