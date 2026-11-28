"""admin basics and invites from the app

Revision ID: e2b8c4d7a1f6
Revises: d9a3b7c1f2e4
Create Date: 2026-11-28 18:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e2b8c4d7a1f6"
down_revision: str | None = "d9a3b7c1f2e4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("suspended_at", sa.DateTime(timezone=True)))
    op.add_column("users", sa.Column("rules_accepted_at", sa.DateTime(timezone=True)))
    for name in ("handle", "email", "idp_subject"):
        op.add_column("invites", sa.Column(name, sa.Text()))
    op.add_column("invites", sa.Column("revoked_at", sa.DateTime(timezone=True)))
    op.create_table(
        "instance_settings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False, server_default="Fedisport"),
        sa.Column("description", sa.Text()),
        sa.Column("about", sa.Text()),
        sa.Column("contact_email", sa.Text()),
        sa.Column("rules", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("signups", sa.Text(), nullable=False, server_default="invite"),
        sa.Column("invites_per_user", sa.Integer(), nullable=False, server_default="5"),
        sa.Column("invite_days", sa.Integer(), nullable=False, server_default="14"),
        sa.Column("default_profile_mode", sa.Text(), nullable=False, server_default="approval"),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("id = 1", name="single_row"),
        sa.CheckConstraint("signups IN ('invite', 'closed')", name="signups_valid"),
        sa.CheckConstraint(
            "default_profile_mode IN ('open', 'approval', 'private')",
            name="default_profile_mode_valid",
        ),
    )
    op.create_table(
        "admin_audit",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("admin_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column(
            "target_user_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="SET NULL")
        ),
        sa.Column("detail", postgresql.JSONB()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )


def downgrade() -> None:
    op.drop_table("admin_audit")
    op.drop_table("instance_settings")
    op.drop_column("invites", "revoked_at")
    for name in ("idp_subject", "email", "handle"):
        op.drop_column("invites", name)
    op.drop_column("users", "rules_accepted_at")
    op.drop_column("users", "suspended_at")
