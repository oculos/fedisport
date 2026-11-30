"""sign-ups without an invite

Revision ID: a7c9e1f3b5d8
Revises: f6b8d0e2a4c7
Create Date: 2026-12-06 15:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a7c9e1f3b5d8"
down_revision: str | None = "f6b8d0e2a4c7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("instance_settings", sa.Column("registrations", sa.Text, nullable=False,
                                                 server_default="invite"))  # fmt: skip
    op.create_check_constraint("registrations_valid", "instance_settings",
                               "registrations IN ('invite', 'approval', 'open')")  # fmt: skip
    op.create_table(
        "signup_requests",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("handle", sa.Text, nullable=False),
        sa.Column("email", sa.Text),
        sa.Column("reason", sa.Text),
        sa.Column("address", sa.Text),
        sa.Column("state", sa.Text, nullable=False, server_default="pending"),
        sa.Column("invite_id", sa.BigInteger, sa.ForeignKey("invites.id", ondelete="SET NULL")),
        sa.Column("decided_by", sa.BigInteger, sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),  # fmt: skip
        sa.CheckConstraint("state IN ('pending', 'approved', 'declined')", name="state_valid"),
    )


def downgrade() -> None:
    op.drop_table("signup_requests")
    op.drop_constraint("registrations_valid", "instance_settings", type_="check")
    op.drop_column("instance_settings", "registrations")
