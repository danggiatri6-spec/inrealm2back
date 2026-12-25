"""Add scoped Region Owner grants.

Revision ID: 0015_region_owner_grants
Revises: 0014_viewer_sessions
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0015_region_owner_grants"
down_revision = "0014_viewer_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "inrealm_region_owner_grants",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("avatar_uuid", sa.String(length=36), nullable=False),
        sa.Column("region_name", sa.String(length=128), nullable=False),
        sa.Column("region_corner", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("granted_by_owner_id", sa.String(length=128), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("avatar_uuid", "region_name", "region_corner", name="uq_inrealm_region_owner_scope"),
    )
    op.create_index("ix_inrealm_region_owner_grants_avatar_uuid", "inrealm_region_owner_grants", ["avatar_uuid"])
    op.create_index("ix_inrealm_region_owner_grants_region_name", "inrealm_region_owner_grants", ["region_name"])
    op.create_index("ix_inrealm_region_owner_grants_granted_by_owner_id", "inrealm_region_owner_grants", ["granted_by_owner_id"])


def downgrade() -> None:
    op.drop_index("ix_inrealm_region_owner_grants_granted_by_owner_id", table_name="inrealm_region_owner_grants")
    op.drop_index("ix_inrealm_region_owner_grants_region_name", table_name="inrealm_region_owner_grants")
    op.drop_index("ix_inrealm_region_owner_grants_avatar_uuid", table_name="inrealm_region_owner_grants")
    op.drop_table("inrealm_region_owner_grants")
