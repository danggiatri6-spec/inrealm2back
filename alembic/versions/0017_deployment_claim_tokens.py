"""Add per-claim deployment execution tokens.

Revision ID: 0017_deployment_claim_tokens
Revises: 0016_scene_avatar_grants
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0017_deployment_claim_tokens"
down_revision = "0016_scene_avatar_grants"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "scene_deployments",
        sa.Column("claim_token_hash", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("scene_deployments", "claim_token_hash")
