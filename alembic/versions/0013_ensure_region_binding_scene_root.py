"""Ensure region_bindings Scene Root columns and allowed avatars table exist.

Revision ID: 0013_ensure_region_binding_scene_root
Revises: 0012_scene_allowed_avatars
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0013_ensure_region_binding_scene_root"
down_revision = "0012_scene_allowed_avatars"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "region_bindings" in existing_tables:
        cols = {c["name"] for c in inspector.get_columns("region_bindings")}
        to_add = [
            ("placement_mode", sa.Column("placement_mode", sa.String(length=32), nullable=False, server_default="parcel_center")),
            ("offset_x", sa.Column("offset_x", sa.Float(), nullable=False, server_default="0.0")),
            ("offset_y", sa.Column("offset_y", sa.Float(), nullable=False, server_default="0.0")),
            ("offset_z", sa.Column("offset_z", sa.Float(), nullable=False, server_default="0.0")),
            ("rotation_yaw_deg", sa.Column("rotation_yaw_deg", sa.Float(), nullable=False, server_default="0.0")),
            ("elevation_mode", sa.Column("elevation_mode", sa.String(length=32), nullable=False, server_default="parcel_ground")),
            ("fixed_altitude_m", sa.Column("fixed_altitude_m", sa.Float(), nullable=True)),
        ]
        added_placement = False
        for name, col in to_add:
            if name not in cols:
                op.add_column("region_bindings", col)
                if name == "placement_mode":
                    added_placement = True
        if added_placement:
            op.execute(
                sa.text(
                    "UPDATE region_bindings "
                    "SET placement_mode = 'manual_anchor', "
                    "    elevation_mode = 'fixed_altitude', "
                    "    fixed_altitude_m = anchor_z "
                    "WHERE anchor_x != 0.0 OR anchor_y != 0.0 OR anchor_z != 0.0"
                )
            )


def downgrade() -> None:
    pass
