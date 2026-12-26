from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import StreamSession, StreamViewCredential, StreamViewTicket


class StreamSessionPersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:")
        StreamSession.__table__.create(self.engine)
        StreamViewTicket.__table__.create(self.engine)
        StreamViewCredential.__table__.create(self.engine)

    def tearDown(self) -> None:
        self.engine.dispose()

    def test_one_owner_can_have_multiple_independent_stream_sessions(self) -> None:
        now = datetime.now(timezone.utc)
        with Session(self.engine) as db:
            db.add_all(
                [
                    StreamSession(
                        id="session-one",
                        owner_id="same-avatar-owner",
                        publisher_token_hash="a" * 64,
                        status="pending",
                        quality_preset="480p24",
                        max_watchers=1,
                        allow_control=False,
                        created_at=now,
                        expires_at=now + timedelta(hours=12),
                    ),
                    StreamSession(
                        id="session-two",
                        owner_id="same-avatar-owner",
                        publisher_token_hash="b" * 64,
                        status="pending",
                        quality_preset="720p30",
                        max_watchers=2,
                        allow_control=True,
                        created_at=now,
                        expires_at=now + timedelta(hours=12),
                    ),
                ]
            )
            db.commit()
            sessions = db.query(StreamSession).filter_by(owner_id="same-avatar-owner").all()

        self.assertEqual({item.id for item in sessions}, {"session-one", "session-two"})

    def test_view_ticket_and_credential_have_separate_session_foreign_keys(self) -> None:
        now = datetime.now(timezone.utc)
        with Session(self.engine) as db:
            db.add(
                StreamSession(
                    id="session-parent",
                    owner_id="owner",
                    publisher_token_hash="c" * 64,
                    status="pending",
                    quality_preset="480p24",
                    max_watchers=1,
                    allow_control=False,
                    created_at=now,
                    expires_at=now + timedelta(hours=1),
                )
            )
            db.flush()
            db.add(
                StreamViewTicket(
                    id="ticket-row",
                    session_id="session-parent",
                    ticket_hash="d" * 64,
                    created_at=now,
                    expires_at=now + timedelta(minutes=2),
                    revoked=False,
                )
            )
            db.flush()
            db.add(
                StreamViewCredential(
                    id="credential-row",
                    session_id="session-parent",
                    ticket_id="ticket-row",
                    credential_hash="e" * 64,
                    created_at=now,
                    expires_at=now + timedelta(minutes=15),
                    revoked=False,
                )
            )
            db.commit()
            self.assertEqual(db.get(StreamViewTicket, "ticket-row").session_id, "session-parent")
            self.assertEqual(db.get(StreamViewCredential, "credential-row").ticket_id, "ticket-row")


if __name__ == "__main__":
    unittest.main()
