"""Add database-backed scene user allowlist and L$/week billing columns.

Revision ID: 0012_scene_allowed_avatars
Revises: 0010_inrealm_parcel_access
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0012_scene_allowed_avatars"
down_revision = "0010_inrealm_parcel_access"
branch_labels = None
depends_on = None


def upgrade() -> None:
    table = op.create_table(
        "inrealm_scene_allowed_avatars",
        sa.Column("avatar_name", sa.String(length=128), primary_key=True),
        sa.Column("label", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("price_linden_per_week_scene", sa.Integer(), nullable=False, server_default="65"),
        sa.Column("max_concurrent_scenes", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("paid_balance_linden", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("auto_bill_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("last_billed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.bulk_insert(
        table,
        [
            {
                "avatar_name": "fashiona",
                "label": "Initial scene user",
                "price_linden_per_week_scene": 65,
                "max_concurrent_scenes": 1,
                "paid_balance_linden": 260,
                "auto_bill_enabled": True,
            }
        ],
    )


def downgrade() -> None:
    op.drop_table("inrealm_scene_allowed_avatars")
