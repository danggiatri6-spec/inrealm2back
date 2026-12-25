"""Add database-backed scene user allowlist table.

Revision ID: 0012_scene_allowed_avatars
Revises: 0011_scene_root_region_binding
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0012_scene_allowed_avatars"
down_revision = "0011_scene_root_region_binding"
branch_labels = None
depends_on = None


def upgrade() -> None:
    table = op.create_table(
        "inrealm_scene_allowed_avatars",
        sa.Column("avatar_name", sa.String(length=128), primary_key=True),
        sa.Column("label", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.bulk_insert(
        table,
        [{"avatar_name": "fashiona", "label": "Initial scene user"}],
    )


def downgrade() -> None:
    op.drop_table("inrealm_scene_allowed_avatars")
