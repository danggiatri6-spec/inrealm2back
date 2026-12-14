"""Add parcel isolation and 3D anchor coordinates to region_bindings.

Revision ID: 0006_parcel_isolation_and_terrain_water
Revises: 0005_scene_deployments
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0006_parcel_isolation_and_terrain_water"
down_revision = "0005_scene_deployments"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("region_bindings", sa.Column("parcel_id", sa.String(length=128), nullable=False, server_default=""))
    op.add_column("region_bindings", sa.Column("anchor_x", sa.Float(), nullable=False, server_default="0.0"))
    op.add_column("region_bindings", sa.Column("anchor_y", sa.Float(), nullable=False, server_default="0.0"))
    op.add_column("region_bindings", sa.Column("anchor_z", sa.Float(), nullable=False, server_default="0.0"))
    op.add_column("region_bindings", sa.Column("hide_outside_parcel", sa.Boolean(), nullable=False, server_default=sa.true()))


def downgrade() -> None:
    op.drop_column("region_bindings", "hide_outside_parcel")
    op.drop_column("region_bindings", "anchor_z")
    op.drop_column("region_bindings", "anchor_y")
    op.drop_column("region_bindings", "anchor_x")
    op.drop_column("region_bindings", "parcel_id")
