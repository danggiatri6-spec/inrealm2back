"""Add per-owner logical storage quota ledger.

Revision ID: 0002_owner_asset_quota
Revises: 0001_initial
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0002_owner_asset_quota"
down_revision = "0001_initial"
branch_labels = None
depends_on = None

DEFAULT_QUOTA_BYTES = 10737418240  # 10 GiB


def upgrade() -> None:
    op.create_table(
        "owner_storage_usage",
        sa.Column("owner_id", sa.String(length=128), nullable=False),
        sa.Column("used_bytes", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("quota_bytes", sa.BigInteger(), nullable=False, server_default=str(DEFAULT_QUOTA_BYTES)),
        sa.PrimaryKeyConstraint("owner_id"),
    )
    op.create_table(
        "owner_asset_blobs",
        sa.Column("owner_id", sa.String(length=128), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint("owner_id", "sha256"),
    )

    # Backfill logical owner usage from existing Scene assets. The same digest
    # is counted once per owner even if it appears in multiple scenes/paths.
    op.execute(
        """
        INSERT INTO owner_asset_blobs (owner_id, sha256, size_bytes)
        SELECT s.owner_id, a.sha256, MAX(a.size_bytes)
        FROM assets AS a
        JOIN scenes AS s ON s.id = a.scene_id
        GROUP BY s.owner_id, a.sha256
        """
    )
    op.execute(
        """
        INSERT INTO owner_storage_usage (owner_id, used_bytes, quota_bytes)
        SELECT owner_id, SUM(size_bytes), 10737418240
        FROM owner_asset_blobs
        GROUP BY owner_id
        """
    )


def downgrade() -> None:
    op.drop_table("owner_asset_blobs")
    op.drop_table("owner_storage_usage")
