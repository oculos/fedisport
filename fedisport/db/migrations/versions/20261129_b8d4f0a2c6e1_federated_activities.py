"""federated activities

Revision ID: b8d4f0a2c6e1
Revises: a7c3e9b1d4f8
Create Date: 2026-11-29 10:00:00
"""

from collections.abc import Sequence

import geoalchemy2
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "b8d4f0a2c6e1"
down_revision: str | None = "a7c3e9b1d4f8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # what followers' servers currently hold of each activity (NULL: nothing sent)
    op.add_column("activities", sa.Column("federated_visibility", sa.Text()))
    op.add_column("activities", sa.Column("federated_at", sa.DateTime(timezone=True)))
    op.add_column("actors", sa.Column("outbox_fetched_at", sa.DateTime(timezone=True)))
    op.create_table(
        "remote_activities",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "actor_id",
            sa.BigInteger(),
            sa.ForeignKey("actors.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("ap_id", sa.Text(), nullable=False, unique=True),
        sa.Column("url", sa.Text()),
        sa.Column("visibility", sa.Text(), nullable=False),
        sa.Column("sport", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("caption", sa.Text()),
        sa.Column("start_time", sa.DateTime(timezone=True), nullable=False),
        sa.Column("utc_offset_min", sa.SmallInteger()),
        sa.Column("distance_m", sa.Float()),
        sa.Column("moving_s", sa.Float()),
        sa.Column("elapsed_s", sa.Float()),
        sa.Column("elevation_gain_m", sa.Float()),
        sa.Column("detail_url", sa.Text()),
        sa.Column(
            "route",
            geoalchemy2.Geometry("LINESTRING", srid=4326, spatial_index=False),
            nullable=True,
        ),
        sa.Column("data", JSONB()),
        sa.Column("received_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.CheckConstraint("visibility IN ('public', 'followers')", name="remote_visibility"),
    )
    op.create_index(
        "remote_activities_actor_start", "remote_activities", ["actor_id", "start_time"]
    )
    op.create_index("remote_activities_start", "remote_activities", ["start_time"])


def downgrade() -> None:
    op.drop_table("remote_activities")
    op.drop_column("actors", "outbox_fetched_at")
    op.drop_column("activities", "federated_at")
    op.drop_column("activities", "federated_visibility")
