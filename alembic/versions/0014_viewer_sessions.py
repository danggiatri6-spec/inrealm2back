"""Replace shared-HMAC nonce records with server-issued viewer sessions.

Revision ID: 0014_viewer_sessions
Revises: 0013_stream_sessions_mainline
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0014_viewer_sessions"
down_revision = "0013_stream_sessions_mainline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "viewer_sessions",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("avatar_uuid", sa.String(length=36), nullable=False),
        sa.Column("username", sa.String(length=64), nullable=False),
        sa.Column("label", sa.String(length=160), nullable=False),
        sa.Column("attestation_ref", sa.String(length=160), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked", sa.Boolean(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_viewer_sessions_token_hash", "viewer_sessions", ["token_hash"], unique=True)
    op.create_index("ix_viewer_sessions_avatar_uuid", "viewer_sessions", ["avatar_uuid"], unique=False)
    op.drop_table("inrealm_sl_request_nonces")


def downgrade() -> None:
    op.create_table(
        "inrealm_sl_request_nonces",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("avatar_uuid", sa.String(length=36), nullable=False),
        sa.Column("nonce", sa.String(length=96), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("avatar_uuid", "nonce", name="uq_inrealm_sl_avatar_nonce"),
    )
    op.create_index("ix_inrealm_sl_request_nonces_avatar_uuid", "inrealm_sl_request_nonces", ["avatar_uuid"])
    op.drop_index("ix_viewer_sessions_avatar_uuid", table_name="viewer_sessions")
    op.drop_index("ix_viewer_sessions_token_hash", table_name="viewer_sessions")
    op.drop_table("viewer_sessions")
