from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app import database
from backend.app.database import Base
from backend.app.models import StreamSession
from backend.app.services.stream_lifecycle import expire_stream_sessions_once


class FakeHub:
    def __init__(self) -> None:
        self.locks: dict[str, asyncio.Lock] = {}
        self.ended: list[tuple[str, str]] = []

    def session_lock(self, session_id: str) -> asyncio.Lock:
        return self.locks.setdefault(session_id, asyncio.Lock())

    async def end_session(self, session_id: str, *, reason: str) -> None:
        self.ended.append((session_id, reason))


class StreamLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_expired_sessions_are_ended_and_active_sessions_are_preserved(self) -> None:
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
        now = datetime.now(timezone.utc)

        db = Session()
        db.add_all(
            [
                StreamSession(
                    id="expired-live",
                    owner_id="owner-a",
                    publisher_token_hash="a" * 64,
                    status="live",
                    quality_preset="480p24",
                    max_watchers=1,
                    allow_control=False,
                    created_at=now - timedelta(hours=1),
                    expires_at=now - timedelta(seconds=1),
                ),
                StreamSession(
                    id="still-active",
                    owner_id="owner-a",
                    publisher_token_hash="b" * 64,
                    status="live",
                    quality_preset="480p24",
                    max_watchers=1,
                    allow_control=False,
                    created_at=now - timedelta(minutes=1),
                    expires_at=now + timedelta(minutes=5),
                ),
            ]
        )
        db.commit()
        db.close()

        hub = FakeHub()
        try:
            with patch.object(database, "SessionLocal", Session):
                expired_count = await expire_stream_sessions_once(now=now, hub=hub)

            self.assertEqual(expired_count, 1)
            self.assertEqual(hub.ended, [("expired-live", "expired")])

            db = Session()
            try:
                expired = db.get(StreamSession, "expired-live")
                active = db.get(StreamSession, "still-active")
                self.assertEqual(expired.status, "ended")
                self.assertIsNotNone(expired.ended_at)
                stored_ended_at = expired.ended_at
                if stored_ended_at.tzinfo is None:
                    stored_ended_at = stored_ended_at.replace(tzinfo=timezone.utc)
                self.assertEqual(stored_ended_at, now)
                self.assertEqual(active.status, "live")
                self.assertIsNone(active.ended_at)
            finally:
                db.close()
        finally:
            engine.dispose()


if __name__ == "__main__":
    unittest.main()
