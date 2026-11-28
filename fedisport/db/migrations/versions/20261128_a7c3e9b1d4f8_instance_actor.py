"""instance actor keys

Revision ID: a7c3e9b1d4f8
Revises: f4c9e1a7b5d2
Create Date: 2026-11-28 23:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a7c3e9b1d4f8"
down_revision: str | None = "f4c9e1a7b5d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # made on first use by federation/instance.py; the private key Fernet-encrypted (KEK)
    op.add_column("instance_settings", sa.Column("actor_public_key_pem", sa.Text()))
    op.add_column("instance_settings", sa.Column("actor_private_key", sa.Text()))


def downgrade() -> None:
    op.drop_column("instance_settings", "actor_private_key")
    op.drop_column("instance_settings", "actor_public_key_pem")
