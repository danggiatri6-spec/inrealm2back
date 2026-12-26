"""Merge mainline region-binding migration with stream gateway migrations.

Revision ID: 0018_merge_mainline_stream_gateway
Revises: 0013_ensure_region_binding_scene_root, 0017_deployment_claim_tokens
"""
from __future__ import annotations

revision = "0018_merge_mainline_stream_gateway"
down_revision = ("0013_ensure_region_binding_scene_root", "0017_deployment_claim_tokens")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
