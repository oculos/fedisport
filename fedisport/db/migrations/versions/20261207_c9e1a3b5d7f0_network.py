"""the Fedisport network: update check and registry

Revision ID: c9e1a3b5d7f0
Revises: b8d0f2a4c6e9
Create Date: 2026-12-07 15:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c9e1a3b5d7f0"
down_revision: str | None = "b8d0f2a4c6e9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS = [
    sa.Column("update_latest", sa.Text),
    sa.Column("update_urgent", sa.Boolean, nullable=False, server_default="false"),
    sa.Column("update_notes", sa.Text),
    sa.Column("update_checked_at", sa.DateTime(timezone=True)),
    sa.Column("hub_state", sa.Text, nullable=False, server_default="none"),
    sa.Column("hub_secret", sa.Text),
    sa.Column("hub_proof", sa.Text),
    sa.Column("hub_email", sa.Text),
    sa.Column("hub_listed", sa.Boolean, nullable=False, server_default="false"),
]


def upgrade() -> None:
    for c in COLUMNS:
        op.add_column("instance_settings", c)


def downgrade() -> None:
    for c in reversed(COLUMNS):
        op.drop_column("instance_settings", c.name)
