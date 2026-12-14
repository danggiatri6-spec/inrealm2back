"""Add SL native scene deployment tasks and node mapping records.

Revision ID: 0005_scene_deployments
Revises: 0004_blob_upload_intents
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0005_scene_deployments"
down_revision = "0004_blob_upload_intents"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "scene_deployments",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("owner_id", sa.String(length=128), nullable=False),
        sa.Column("scene_id", sa.String(length=128), sa.ForeignKey("scenes.id"), nullable=False),
        sa.Column("revision_number", sa.Integer(), nullable=False),
        sa.Column("gateway_id", sa.String(length=64), sa.ForeignKey("gateway_credentials.id"), nullable=False),
        sa.Column("region_name", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("region_corner", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="queued"),
        sa.Column("stage", sa.String(length=64), nullable=False, server_default="queued"),
        sa.Column("upload_progress", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("deploy_progress", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("sl_object_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("node_mappings_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_scene_deployments_owner_id", "scene_deployments", ["owner_id"])
    op.create_index("ix_scene_deployments_scene_id", "scene_deployments", ["scene_id"])
    op.create_index("ix_scene_deployments_gateway_id", "scene_deployments", ["gateway_id"])
    op.create_index("ix_scene_deployments_status", "scene_deployments", ["status"])


def downgrade() -> None:
    op.drop_index("ix_scene_deployments_status", table_name="scene_deployments")
    op.drop_index("ix_scene_deployments_gateway_id", table_name="scene_deployments")
    op.drop_index("ix_scene_deployments_scene_id", table_name="scene_deployments")
    op.drop_index("ix_scene_deployments_owner_id", table_name="scene_deployments")
    op.drop_table("scene_deployments")
