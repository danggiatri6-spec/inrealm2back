"""Add opt-in mobile touch control flag to stream sessions.

Revision ID: 0012_stream_control
Revises: 0011_stream_sessions
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0012_stream_control"
down_revision = "0011_stream_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "stream_sessions",
        sa.Column("allow_control", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("stream_sessions", "allow_control")
