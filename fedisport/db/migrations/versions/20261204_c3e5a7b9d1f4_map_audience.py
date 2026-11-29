"""map audience: everyone, this server, or only the owner

Revision ID: c3e5a7b9d1f4
Revises: b2d4f6a8c1e3
Create Date: 2026-12-04 15:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c3e5a7b9d1f4"
down_revision: str | None = "b2d4f6a8c1e3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("map_audience", sa.Text, nullable=False,
                                     server_default="everyone"))  # fmt: skip
    op.execute("UPDATE users SET map_audience = 'server' WHERE NOT federate_map")
    op.create_check_constraint(
        "map_audience_valid", "users", "map_audience IN ('everyone', 'server', 'owner')"
    )
    op.drop_column("users", "federate_map")


def downgrade() -> None:
    op.add_column("users", sa.Column("federate_map", sa.Boolean, nullable=False,
                                     server_default="true"))  # fmt: skip
    op.execute("UPDATE users SET federate_map = map_audience = 'everyone'")
    op.drop_constraint("map_audience_valid", "users", type_="check")
    op.drop_column("users", "map_audience")
