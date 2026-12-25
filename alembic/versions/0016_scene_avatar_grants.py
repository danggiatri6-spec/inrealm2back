"""Add scene-specific SL avatar rez grants.

Revision ID: 0016_scene_avatar_grants
Revises: 0015_region_owner_grants
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0016_scene_avatar_grants"
down_revision = "0015_region_owner_grants"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "scene_avatar_grants",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("scene_id", sa.String(length=128), sa.ForeignKey("scenes.id", ondelete="CASCADE"), nullable=False),
        sa.Column("avatar_uuid", sa.String(length=36), nullable=False),
        sa.Column("granted_by_owner_id", sa.String(length=128), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("scene_id", "avatar_uuid", name="uq_scene_avatar_grant"),
    )
    op.create_index("ix_scene_avatar_grants_scene_id", "scene_avatar_grants", ["scene_id"])
    op.create_index("ix_scene_avatar_grants_avatar_uuid", "scene_avatar_grants", ["avatar_uuid"])
    op.create_index("ix_scene_avatar_grants_granted_by_owner_id", "scene_avatar_grants", ["granted_by_owner_id"])


def downgrade() -> None:
    op.drop_index("ix_scene_avatar_grants_granted_by_owner_id", table_name="scene_avatar_grants")
    op.drop_index("ix_scene_avatar_grants_avatar_uuid", table_name="scene_avatar_grants")
    op.drop_index("ix_scene_avatar_grants_scene_id", table_name="scene_avatar_grants")
    op.drop_table("scene_avatar_grants")
