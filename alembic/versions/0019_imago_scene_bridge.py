"""Add one-time Imago scene bridge token tracking.

Revision ID: 0019_imago_scene_bridge
Revises: 0018_merge_mainline_stream_gateway
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0019_imago_scene_bridge"
down_revision = "0018_merge_mainline_stream_gateway"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "imago_bridge_token_uses",
        sa.Column("token_id", sa.String(length=128), primary_key=True),
        sa.Column("imago_user_id", sa.String(length=128), nullable=False),
        sa.Column("source_scene_id", sa.String(length=128), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_imago_bridge_token_uses_imago_user_id",
        "imago_bridge_token_uses",
        ["imago_user_id"],
    )
    op.create_index(
        "ix_imago_bridge_token_uses_source_scene_id",
        "imago_bridge_token_uses",
        ["source_scene_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_imago_bridge_token_uses_source_scene_id", table_name="imago_bridge_token_uses")
    op.drop_index("ix_imago_bridge_token_uses_imago_user_id", table_name="imago_bridge_token_uses")
    op.drop_table("imago_bridge_token_uses")
