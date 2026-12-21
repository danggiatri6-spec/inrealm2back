"""Add owner-managed parcel build ACLs.

Revision ID: 0010_inrealm_parcel_access
Revises: 0009_sl_inventory_instances
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0010_inrealm_parcel_access"
down_revision = "0009_sl_inventory_instances"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "inrealm_parcel_access",
        sa.Column("parcel_uuid", sa.String(length=36), primary_key=True),
        sa.Column("manager_owner_id", sa.String(length=128), nullable=False),
        sa.Column("parcel_owner_avatar_uuid", sa.String(length=36), nullable=False),
        sa.Column("builder_avatar_uuids_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_inrealm_parcel_access_manager_owner_id",
        "inrealm_parcel_access",
        ["manager_owner_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_inrealm_parcel_access_manager_owner_id", table_name="inrealm_parcel_access")
    op.drop_table("inrealm_parcel_access")
