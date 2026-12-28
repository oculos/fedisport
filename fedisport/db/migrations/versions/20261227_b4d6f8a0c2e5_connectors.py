"""connectors: services that send activities in

Revision ID: b4d6f8a0c2e5
Revises: a3c5e7f9b1d4
Create Date: 2026-12-27 16:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b4d6f8a0c2e5"
down_revision: str | None = "a3c5e7f9b1d4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KINDS_OLD = ("follow", "follow_accepted", "like", "comment", "reply", "comment_like",
             "garmin_key", "moved", "report")  # fmt: skip
KINDS_NEW = (*KINDS_OLD, "connector")


def _kinds(kinds) -> None:
    op.drop_constraint("kind_valid", "notifications", type_="check")
    op.create_check_constraint(
        "kind_valid", "notifications", "kind IN (" + ", ".join(f"'{k}'" for k in kinds) + ")"
    )


def upgrade() -> None:
    now = sa.text("now()")
    op.create_table(
        "connectors",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("source", sa.Text, nullable=False, unique=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("descriptor_url", sa.Text, nullable=False, unique=True),
        sa.Column("key_id", sa.Text, nullable=False),
        sa.Column("public_key_pem", sa.Text, nullable=False),
        sa.Column("link_url", sa.Text, nullable=False),
        sa.Column("unlink_url", sa.Text, nullable=False),
        sa.Column("enabled", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
    )
    op.create_table(
        "connector_links",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("connector_id", sa.Integer,
                  sa.ForeignKey("connectors.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.BigInteger,
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token", sa.Text, nullable=False, unique=True),
        sa.Column("state", sa.Text, nullable=False),
        sa.Column("visibility", sa.Text, nullable=False),
        sa.Column("shares", sa.Text, nullable=False),
        sa.Column("reason", sa.Text),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
        sa.CheckConstraint("state IN ('pending', 'active', 'paused', 'ended')",
                           name="state_valid"),
        sa.CheckConstraint("visibility IN ('public', 'followers', 'private')",
                           name="visibility_valid"),
        sa.CheckConstraint("shares IN ('both', 'map', 'photos')", name="shares_valid"),
    )  # fmt: skip
    op.create_index("connector_links_one_live", "connector_links", ["connector_id", "user_id"],
                    unique=True, postgresql_where=sa.text("state <> 'ended'"))  # fmt: skip
    op.create_table(
        "connector_items",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("connector_id", sa.Integer,
                  sa.ForeignKey("connectors.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.BigInteger,
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("external_id", sa.Text, nullable=False),
        sa.Column("activity_id", sa.BigInteger,
                  sa.ForeignKey("activities.id", ondelete="SET NULL")),
        sa.Column("source_file_id", sa.BigInteger,
                  sa.ForeignKey("source_files.id", ondelete="SET NULL")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=now),
        sa.UniqueConstraint("connector_id", "user_id", "external_id",
                            name="connector_items_once"),
    )  # fmt: skip
    _kinds(KINDS_NEW)


def downgrade() -> None:
    op.execute("DELETE FROM notifications WHERE kind = 'connector'")
    _kinds(KINDS_OLD)
    op.drop_table("connector_items")
    op.drop_table("connector_links")
    op.drop_table("connectors")
