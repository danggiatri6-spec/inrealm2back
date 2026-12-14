"""Track durable content-addressed blob upload attempts.

Revision ID: 0004_blob_upload_intents
Revises: 0003_gateway_bound_asset_grants
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0004_blob_upload_intents"
down_revision = "0003_gateway_bound_asset_grants"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "blob_upload_intents",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("owner_id", sa.String(length=128), nullable=False),
        sa.Column("scene_id", sa.String(length=128), nullable=False),
        sa.Column("asset_path", sa.String(length=512), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("media_type", sa.String(length=128), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "state IN ('pending', 'stored', 'committed', 'failed')",
            name="ck_blob_upload_intent_state",
        ),
        sa.CheckConstraint(
            "size_bytes >= 0",
            name="ck_blob_upload_intent_size_nonnegative",
        ),
    )
    op.create_index("ix_blob_upload_intents_sha256", "blob_upload_intents", ["sha256"])
    op.create_index("ix_blob_upload_intents_owner_id", "blob_upload_intents", ["owner_id"])
    op.create_index("ix_blob_upload_intents_scene_id", "blob_upload_intents", ["scene_id"])
    op.create_index("ix_blob_upload_intents_state", "blob_upload_intents", ["state"])
    op.create_index("ix_blob_upload_intents_expires_at", "blob_upload_intents", ["expires_at"])
    op.create_index(
        "ix_blob_upload_intents_digest_state",
        "blob_upload_intents",
        ["sha256", "state"],
    )


def downgrade() -> None:
    op.drop_index("ix_blob_upload_intents_digest_state", table_name="blob_upload_intents")
    op.drop_index("ix_blob_upload_intents_expires_at", table_name="blob_upload_intents")
    op.drop_index("ix_blob_upload_intents_state", table_name="blob_upload_intents")
    op.drop_index("ix_blob_upload_intents_scene_id", table_name="blob_upload_intents")
    op.drop_index("ix_blob_upload_intents_owner_id", table_name="blob_upload_intents")
    op.drop_index("ix_blob_upload_intents_sha256", table_name="blob_upload_intents")
    op.drop_table("blob_upload_intents")
