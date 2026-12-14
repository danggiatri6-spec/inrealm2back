"""Bind asset grants to revocable SL gateways.

Revision ID: 0003_gateway_bound_asset_grants
Revises: 0002_owner_asset_quota
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0003_gateway_bound_asset_grants"
down_revision = "0002_owner_asset_quota"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existing grants have no trustworthy gateway provenance. Revoke them
    # during migration rather than leave legacy bearer URLs outside the new
    # gateway-revocation boundary.
    op.add_column(
        "asset_grants",
        sa.Column("gateway_id", sa.String(length=64), nullable=True),
    )
    op.execute("DELETE FROM asset_grants")
    with op.batch_alter_table("asset_grants") as batch_op:
        batch_op.alter_column(
            "gateway_id",
            existing_type=sa.String(length=64),
            nullable=False,
        )
    op.create_index("ix_asset_grants_gateway_id", "asset_grants", ["gateway_id"])


def downgrade() -> None:
    op.drop_index("ix_asset_grants_gateway_id", table_name="asset_grants")
    with op.batch_alter_table("asset_grants") as batch_op:
        batch_op.drop_column("gateway_id")
