"""Add SL-linked InRealm inventory, parcel instances, and signed-request nonces.

Revision ID: 0009_sl_inventory_instances
Revises: 0008_rezzer_scene_presets
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0009_sl_inventory_instances"
down_revision = "0008_rezzer_scene_presets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "inrealm_sl_inventory_items",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("sl_avatar_uuid", sa.String(length=36), nullable=True),
        sa.Column("sl_username", sa.String(length=64), nullable=False),
        sa.Column("purchase_ref", sa.String(length=128), nullable=False),
        sa.Column("asset_id", sa.String(length=128), nullable=False),
        sa.Column("asset_url", sa.String(length=2048), nullable=False),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("category", sa.String(length=64), nullable=False, server_default="decor"),
        sa.Column("allow_copy", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("deployed_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("purchase_ref", name="uq_inrealm_purchase_ref"),
    )
    op.create_index("ix_inrealm_sl_inventory_items_sl_avatar_uuid", "inrealm_sl_inventory_items", ["sl_avatar_uuid"])
    op.create_index("ix_inrealm_sl_inventory_items_sl_username", "inrealm_sl_inventory_items", ["sl_username"])
    op.create_index("ix_inrealm_sl_inventory_items_asset_id", "inrealm_sl_inventory_items", ["asset_id"])

    op.create_table(
        "inrealm_parcel_instances",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("parcel_uuid", sa.String(length=36), nullable=False),
        sa.Column("owner_avatar_uuid", sa.String(length=36), nullable=False),
        sa.Column("inventory_item_id", sa.String(length=64), sa.ForeignKey("inrealm_sl_inventory_items.id"), nullable=False),
        sa.Column("asset_id", sa.String(length=128), nullable=False),
        sa.Column("asset_url", sa.String(length=2048), nullable=False),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("allow_copy", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("position_json", sa.Text(), nullable=False, server_default="[0,0,0]"),
        sa.Column("rotation_json", sa.Text(), nullable=False, server_default="[0,0,0]"),
        sa.Column("scale_json", sa.Text(), nullable=False, server_default="[1,1,1]"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_inrealm_parcel_instances_parcel_uuid", "inrealm_parcel_instances", ["parcel_uuid"])
    op.create_index("ix_inrealm_parcel_instances_owner_avatar_uuid", "inrealm_parcel_instances", ["owner_avatar_uuid"])
    op.create_index("ix_inrealm_parcel_instances_inventory_item_id", "inrealm_parcel_instances", ["inventory_item_id"])
    op.create_index("ix_inrealm_parcel_instances_asset_id", "inrealm_parcel_instances", ["asset_id"])

    op.create_table(
        "inrealm_sl_request_nonces",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("avatar_uuid", sa.String(length=36), nullable=False),
        sa.Column("nonce", sa.String(length=96), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("avatar_uuid", "nonce", name="uq_inrealm_sl_avatar_nonce"),
    )
    op.create_index("ix_inrealm_sl_request_nonces_avatar_uuid", "inrealm_sl_request_nonces", ["avatar_uuid"])


def downgrade() -> None:
    op.drop_index("ix_inrealm_sl_request_nonces_avatar_uuid", table_name="inrealm_sl_request_nonces")
    op.drop_table("inrealm_sl_request_nonces")
    op.drop_index("ix_inrealm_parcel_instances_asset_id", table_name="inrealm_parcel_instances")
    op.drop_index("ix_inrealm_parcel_instances_inventory_item_id", table_name="inrealm_parcel_instances")
    op.drop_index("ix_inrealm_parcel_instances_owner_avatar_uuid", table_name="inrealm_parcel_instances")
    op.drop_index("ix_inrealm_parcel_instances_parcel_uuid", table_name="inrealm_parcel_instances")
    op.drop_table("inrealm_parcel_instances")
    op.drop_index("ix_inrealm_sl_inventory_items_asset_id", table_name="inrealm_sl_inventory_items")
    op.drop_index("ix_inrealm_sl_inventory_items_sl_username", table_name="inrealm_sl_inventory_items")
    op.drop_index("ix_inrealm_sl_inventory_items_sl_avatar_uuid", table_name="inrealm_sl_inventory_items")
    op.drop_table("inrealm_sl_inventory_items")
