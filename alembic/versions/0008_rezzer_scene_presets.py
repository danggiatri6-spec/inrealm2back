"""Add rezzer_scene_presets table and active_rezzer_scene column on region_bindings.

Revision ID: 0008_rezzer_scene_presets
Revises: 0007_gateway_heartbeat
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0008_rezzer_scene_presets"
down_revision = "0007_gateway_heartbeat"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "region_bindings",
        sa.Column("active_rezzer_scene", sa.String(length=128), nullable=False, server_default=""),
    )
    op.create_table(
        "rezzer_scene_presets",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("owner_id", sa.String(length=128), nullable=False),
        sa.Column(
            "binding_id",
            sa.Integer(),
            sa.ForeignKey("region_bindings.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("rezzer_scene_name", sa.String(length=128), nullable=False),
        sa.Column("inrealm_scene_id", sa.String(length=64), sa.ForeignKey("scenes.id"), nullable=False),
        sa.Column("label", sa.String(length=160), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("binding_id", "rezzer_scene_name", name="uq_binding_rezzer_scene"),
    )
    op.create_index("ix_rezzer_scene_presets_owner_id", "rezzer_scene_presets", ["owner_id"])
    op.create_index("ix_rezzer_scene_presets_binding_id", "rezzer_scene_presets", ["binding_id"])
    op.create_index("ix_rezzer_scene_presets_inrealm_scene_id", "rezzer_scene_presets", ["inrealm_scene_id"])


def downgrade() -> None:
    op.drop_index("ix_rezzer_scene_presets_inrealm_scene_id", table_name="rezzer_scene_presets")
    op.drop_index("ix_rezzer_scene_presets_binding_id", table_name="rezzer_scene_presets")
    op.drop_index("ix_rezzer_scene_presets_owner_id", table_name="rezzer_scene_presets")
    op.drop_table("rezzer_scene_presets")
    op.drop_column("region_bindings", "active_rezzer_scene")
