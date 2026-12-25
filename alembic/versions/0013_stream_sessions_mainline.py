"""Add persistent mobile WebRTC stream sessions and watcher credentials.

Revision ID: 0013_stream_sessions_mainline
Revises: 0012_scene_allowed_avatars
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0013_stream_sessions_mainline"
down_revision = "0012_scene_allowed_avatars"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "stream_sessions",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("owner_id", sa.String(length=128), nullable=False),
        sa.Column("publisher_token_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column("quality_preset", sa.String(length=16), nullable=False, server_default="480p24"),
        sa.Column("max_watchers", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("allow_control", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("viewers_revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_publisher_seen_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_stream_sessions_owner_id", "stream_sessions", ["owner_id"])
    op.create_index("ix_stream_sessions_publisher_token_hash", "stream_sessions", ["publisher_token_hash"], unique=True)

    op.create_table(
        "stream_view_tickets",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("session_id", sa.String(length=64), sa.ForeignKey("stream_sessions.id"), nullable=False),
        sa.Column("ticket_hash", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("redeemed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_index("ix_stream_view_tickets_session_id", "stream_view_tickets", ["session_id"])
    op.create_index("ix_stream_view_tickets_ticket_hash", "stream_view_tickets", ["ticket_hash"], unique=True)

    op.create_table(
        "stream_view_credentials",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("session_id", sa.String(length=64), sa.ForeignKey("stream_sessions.id"), nullable=False),
        sa.Column("ticket_id", sa.String(length=64), sa.ForeignKey("stream_view_tickets.id"), nullable=True),
        sa.Column("credential_hash", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_stream_view_credentials_session_id", "stream_view_credentials", ["session_id"])
    op.create_index("ix_stream_view_credentials_credential_hash", "stream_view_credentials", ["credential_hash"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_stream_view_credentials_credential_hash", table_name="stream_view_credentials")
    op.drop_index("ix_stream_view_credentials_session_id", table_name="stream_view_credentials")
    op.drop_table("stream_view_credentials")
    op.drop_index("ix_stream_view_tickets_ticket_hash", table_name="stream_view_tickets")
    op.drop_index("ix_stream_view_tickets_session_id", table_name="stream_view_tickets")
    op.drop_table("stream_view_tickets")
    op.drop_index("ix_stream_sessions_publisher_token_hash", table_name="stream_sessions")
    op.drop_index("ix_stream_sessions_owner_id", table_name="stream_sessions")
    op.drop_table("stream_sessions")
