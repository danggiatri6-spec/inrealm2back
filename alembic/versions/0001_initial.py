"""Initial InRealm2 Cloud schema baseline.

Revision ID: 0001_initial
Revises:
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Keep this baseline immutable. Do not derive historical schema from the
    # live ORM metadata: future model edits belong in new Alembic revisions.
    op.create_table(
        "owner_credentials",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("owner_id", sa.String(length=128), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("label", sa.String(length=160), nullable=False),
        sa.Column("revoked", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_owner_credentials_owner_id", "owner_credentials", ["owner_id"])
    op.create_index("ix_owner_credentials_token_hash", "owner_credentials", ["token_hash"], unique=True)

    op.create_table(
        "scenes",
        sa.Column("id", sa.String(length=128), nullable=False),
        sa.Column("owner_id", sa.String(length=128), nullable=False),
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("visibility", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("current_revision", sa.Integer(), nullable=False),
        sa.Column("source_scene_id", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_scenes_owner_id", "scenes", ["owner_id"])

    op.create_table(
        "scene_revisions",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("scene_id", sa.String(length=128), nullable=False),
        sa.Column("revision_number", sa.Integer(), nullable=False),
        sa.Column("manifest_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["scene_id"], ["scenes.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("scene_id", "revision_number", name="uq_scene_revision"),
    )
    op.create_index("ix_scene_revisions_scene_id", "scene_revisions", ["scene_id"])

    op.create_table(
        "assets",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("scene_id", sa.String(length=128), nullable=False),
        sa.Column("asset_path", sa.String(length=512), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("media_type", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["scene_id"], ["scenes.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("scene_id", "asset_path", "sha256", name="uq_scene_path_sha"),
    )
    op.create_index("ix_assets_scene_id", "assets", ["scene_id"])
    op.create_index("ix_assets_sha256", "assets", ["sha256"])

    op.create_table(
        "gateway_credentials",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("owner_id", sa.String(length=128), nullable=False),
        sa.Column("token_hash", sa.String(length=128), nullable=False),
        sa.Column("label", sa.String(length=160), nullable=False),
        sa.Column("revoked", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("rotated_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash"),
    )
    op.create_index("ix_gateway_credentials_owner_id", "gateway_credentials", ["owner_id"])

    op.create_table(
        "region_bindings",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("gateway_id", sa.String(length=64), nullable=False),
        sa.Column("scene_id", sa.String(length=128), nullable=False),
        sa.Column("region_name", sa.String(length=128), nullable=False),
        sa.Column("region_corner", sa.String(length=128), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["gateway_id"], ["gateway_credentials.id"]),
        sa.ForeignKeyConstraint(["scene_id"], ["scenes.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_region_bindings_gateway_id", "region_bindings", ["gateway_id"])
    op.create_index("ix_region_bindings_scene_id", "region_bindings", ["scene_id"])

    op.create_table(
        "preview_tickets",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("ticket_hash", sa.String(length=128), nullable=False),
        sa.Column("scene_id", sa.String(length=128), nullable=False),
        sa.Column("revision_number", sa.Integer(), nullable=False),
        sa.Column("avatar_id", sa.String(length=64), nullable=False),
        sa.Column("gateway_id", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("redeemed", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_preview_tickets_scene_id", "preview_tickets", ["scene_id"])
    op.create_index("ix_preview_tickets_ticket_hash", "preview_tickets", ["ticket_hash"], unique=True)
    op.create_index("ix_preview_tickets_avatar_id", "preview_tickets", ["avatar_id"])

    op.create_table(
        "asset_grants",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("grant_hash", sa.String(length=128), nullable=False),
        sa.Column("scene_id", sa.String(length=128), nullable=False),
        sa.Column("revision_number", sa.Integer(), nullable=False),
        sa.Column("asset_path", sa.String(length=512), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_asset_grants_grant_hash", "asset_grants", ["grant_hash"], unique=True)

    op.create_table(
        "revision_assets",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("revision_id", sa.Integer(), nullable=False),
        sa.Column("asset_path", sa.String(length=512), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("media_type", sa.String(length=128), nullable=False),
        sa.ForeignKeyConstraint(["revision_id"], ["scene_revisions.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("revision_id", "asset_path", name="uq_rev_path"),
    )
    op.create_index("ix_revision_assets_revision_id", "revision_assets", ["revision_id"])


def downgrade() -> None:
    op.drop_index("ix_revision_assets_revision_id", table_name="revision_assets")
    op.drop_table("revision_assets")
    op.drop_index("ix_asset_grants_grant_hash", table_name="asset_grants")
    op.drop_table("asset_grants")
    op.drop_index("ix_preview_tickets_avatar_id", table_name="preview_tickets")
    op.drop_index("ix_preview_tickets_ticket_hash", table_name="preview_tickets")
    op.drop_index("ix_preview_tickets_scene_id", table_name="preview_tickets")
    op.drop_table("preview_tickets")
    op.drop_index("ix_region_bindings_scene_id", table_name="region_bindings")
    op.drop_index("ix_region_bindings_gateway_id", table_name="region_bindings")
    op.drop_table("region_bindings")
    op.drop_index("ix_gateway_credentials_owner_id", table_name="gateway_credentials")
    op.drop_table("gateway_credentials")
    op.drop_index("ix_assets_sha256", table_name="assets")
    op.drop_index("ix_assets_scene_id", table_name="assets")
    op.drop_table("assets")
    op.drop_index("ix_scene_revisions_scene_id", table_name="scene_revisions")
    op.drop_table("scene_revisions")
    op.drop_index("ix_scenes_owner_id", table_name="scenes")
    op.drop_table("scenes")
    op.drop_index("ix_owner_credentials_token_hash", table_name="owner_credentials")
    op.drop_index("ix_owner_credentials_owner_id", table_name="owner_credentials")
    op.drop_table("owner_credentials")
