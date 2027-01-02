"""Add inrealm_ai_help_config table for AI Help module & admin-managed API key.

Revision ID: 0019_ai_help_config
Revises: 0018_merge_mainline_stream_gateway
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0019_ai_help_config"
down_revision = "0018_merge_mainline_stream_gateway"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "inrealm_ai_help_config" in inspector.get_table_names():
        return
    op.create_table(
        "inrealm_ai_help_config",
        sa.Column("id", sa.String(length=32), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("provider", sa.String(length=32), nullable=False, server_default="deepseek"),
        sa.Column("api_base_url", sa.String(length=256), nullable=False, server_default="https://api.deepseek.com"),
        sa.Column("model_name", sa.String(length=64), nullable=False, server_default="deepseek-flash"),
        sa.Column("api_key", sa.Text(), nullable=False, server_default=""),
        sa.Column("user_guide_markdown", sa.Text(), nullable=False, server_default=""),
        sa.Column("refusal_message", sa.Text(), nullable=False, server_default=""),
        sa.Column("max_tokens", sa.Integer(), nullable=False, server_default="350"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("inrealm_ai_help_config")
