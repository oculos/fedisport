"""domain blocks

Revision ID: e8a4c6d2f1b3
Revises: d7f3b5c1e9a2
Create Date: 2026-12-03 09:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e8a4c6d2f1b3"
down_revision: str | None = "d7f3b5c1e9a2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SEV = "severity IN ('noop', 'silence', 'suspend')"


def _now():
    return sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                     nullable=False)  # fmt: skip


def upgrade() -> None:
    op.create_table(
        "block_sources",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("url", sa.Text, nullable=False, unique=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("mode", sa.Text, nullable=False, server_default="review"),
        sa.Column("listed", sa.Integer),
        sa.Column("checked_at", sa.DateTime(timezone=True)),
        sa.Column("last_error", sa.Text),
        sa.Column("created_by", sa.BigInteger, sa.ForeignKey("users.id", ondelete="SET NULL")),
        _now(),
        sa.CheckConstraint("mode IN ('review', 'auto')", name="mode_valid"),
    )
    op.create_table(
        "domain_blocks",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("domain", sa.Text, nullable=False, unique=True),
        sa.Column("severity", sa.Text, nullable=False),
        sa.Column("reject_media", sa.Boolean, nullable=False, server_default="false"),
        sa.Column("public_comment", sa.Text),
        sa.Column("private_comment", sa.Text),
        sa.Column("obfuscate", sa.Boolean, nullable=False, server_default="false"),
        sa.Column(
            "source_id", sa.Integer, sa.ForeignKey("block_sources.id", ondelete="SET NULL")
        ),  # fmt: skip
        sa.Column("created_by", sa.BigInteger, sa.ForeignKey("users.id", ondelete="SET NULL")),
        _now(),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),  # fmt: skip
        sa.CheckConstraint(SEV, name="severity_valid"),
    )
    op.create_table(
        "block_suggestions",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "source_id",
            sa.Integer,
            sa.ForeignKey("block_sources.id", ondelete="CASCADE"),
            nullable=False,
        ),  # fmt: skip
        sa.Column("domain", sa.Text, nullable=False),
        sa.Column("severity", sa.Text, nullable=False),
        sa.Column("reject_media", sa.Boolean, nullable=False, server_default="false"),
        sa.Column("public_comment", sa.Text),
        sa.Column("state", sa.Text, nullable=False, server_default="pending"),
        _now(),
        sa.UniqueConstraint("source_id", "domain"),
        sa.CheckConstraint(SEV, name="severity_valid"),
        sa.CheckConstraint("state IN ('pending', 'dismissed')", name="state_valid"),
    )
    op.add_column("instance_settings", sa.Column("publish_blocks", sa.Text, nullable=False,
                                                 server_default="off"))  # fmt: skip


def downgrade() -> None:
    op.drop_column("instance_settings", "publish_blocks")
    op.drop_table("block_suggestions")
    op.drop_table("domain_blocks")
    op.drop_table("block_sources")
