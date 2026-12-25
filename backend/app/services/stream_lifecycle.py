"""Background lifecycle cleanup for expired mobile stream sessions."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import update

from .. import database
from ..models import StreamSession
from .stream_signaling import signaling_hub

logger = logging.getLogger(__name__)


def _aware(value: datetime) -> datetime:
    """SQLite may return naive datetimes for timezone-aware columns."""
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


async def expire_stream_sessions_once(
    *,
    now: datetime | None = None,
    hub: Any | None = None,
) -> int:
    """Mark expired sessions ended and close their local/distributed sockets."""
    now = now or datetime.now(timezone.utc)
    target = hub or signaling_hub
    db = database.SessionLocal()
    try:
        candidates = (
            db.query(StreamSession.id)
            .filter(
                StreamSession.status != "ended",
                StreamSession.expires_at <= now,
            )
            .all()
        )
        session_ids = [row[0] for row in candidates]
    finally:
        db.close()

    expired = 0
    for session_id in session_ids:
        async with target.session_lock(session_id):
            db = database.SessionLocal()
            try:
                # The conditional UPDATE makes expiry idempotent across workers:
                # only the worker that changes the row broadcasts session_ended.
                result = db.execute(
                    update(StreamSession)
                    .where(
                        StreamSession.id == session_id,
                        StreamSession.status != "ended",
                        StreamSession.expires_at <= now,
                    )
                    .values(status="ended", ended_at=now)
                    .execution_options(synchronize_session=False)
                )
                db.commit()
                changed = result.rowcount == 1
            finally:
                db.close()
            if changed:
                expired += 1
                await target.end_session(session_id, reason="expired")
    return expired


async def run_stream_expiry_sweeper(
    stop_event: asyncio.Event,
    *,
    interval_seconds: float = 5.0,
    hub: Any | None = None,
) -> None:
    """Periodically expire sessions; stop promptly during application shutdown."""
    if interval_seconds <= 0:
        raise ValueError("interval_seconds must be positive")
    while not stop_event.is_set():
        try:
            await expire_stream_sessions_once(hub=hub)
        except Exception:
            logger.exception("Stream session expiry sweep failed")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
        except asyncio.TimeoutError:
            pass
