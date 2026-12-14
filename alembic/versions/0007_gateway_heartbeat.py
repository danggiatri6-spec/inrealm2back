"""Add gateway heartbeat telemetry fields to gateway_credentials.

Revision ID: 0007_gateway_heartbeat
Revises: 0006_parcel_isolation_and_terrain_water
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0007_gateway_heartbeat"
down_revision = "0006_parcel_isolation_and_terrain_water"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("gateway_credentials", sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("gateway_credentials", sa.Column("last_region_name", sa.String(length=128), nullable=True))
    op.add_column("gateway_credentials", sa.Column("last_region_corner", sa.String(length=128), nullable=True))
    op.add_column("gateway_credentials", sa.Column("last_binding_id", sa.Integer(), nullable=True))
    op.add_column("gateway_credentials", sa.Column("last_layer_count", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("gateway_credentials", "last_layer_count")
    op.drop_column("gateway_credentials", "last_binding_id")
    op.drop_column("gateway_credentials", "last_region_corner")
    op.drop_column("gateway_credentials", "last_region_name")
    op.drop_column("gateway_credentials", "last_seen_at")
