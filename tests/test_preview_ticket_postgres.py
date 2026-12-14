from __future__ import annotations

import json
import os
import threading
import unittest
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from backend.app.database import Base
from backend.app.models import GatewayCredential, PreviewTicket, Scene, SceneRevision
from backend.app.routers.preview import preview_bootstrap
from backend.app.security import hash_token


DATABASE_URL = os.getenv("TEST_DATABASE_URL", "")


@unittest.skipUnless(
    DATABASE_URL.startswith(("postgresql://", "postgresql+psycopg://")),
    "requires TEST_DATABASE_URL pointing to PostgreSQL",
)
class PostgreSQLPreviewTicketConcurrencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.engine = create_engine(DATABASE_URL, pool_pre_ping=True)
        Base.metadata.create_all(cls.engine)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.engine.dispose()

    def test_two_independent_sessions_can_redeem_ticket_exactly_once(self) -> None:
        suffix = uuid.uuid4().hex
        scene_id = f"scene-concurrency-{suffix}"
        ticket_id = f"pt-concurrency-{suffix}"
        gateway_id = f"gateway-concurrency-{suffix}"
        raw_ticket = f"tkt-concurrency-{suffix}"

        with Session(self.engine) as setup:
            setup.add(Scene(id=scene_id, owner_id="owner-concurrency", title="Concurrency test", visibility="unlisted", status="published"))
            setup.flush()
            setup.add(GatewayCredential(
                id=gateway_id,
                owner_id="owner-concurrency",
                token_hash=hash_token(f"gateway-token-{suffix}"),
                revoked=False,
            ))
            setup.add(SceneRevision(
                scene_id=scene_id,
                revision_number=1,
                manifest_json=json.dumps({"format": "inrealm-scene-pack", "formatVersion": 1}),
            ))
            setup.add(PreviewTicket(
                id=ticket_id,
                ticket_hash=hash_token(raw_ticket),
                scene_id=scene_id,
                revision_number=1,
                avatar_id="avatar-concurrency",
                gateway_id=gateway_id,
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                redeemed=False,
            ))
            setup.commit()

        both_at_claim = threading.Barrier(2, timeout=10)
        outcomes: list[str] = []
        outcome_lock = threading.Lock()

        def synchronize_claim(conn, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith("UPDATE PREVIEW_TICKETS"):
                # Both independent transactions have passed the initial ticket
                # lookup and reached the conditional UPDATE before either proceeds.
                both_at_claim.wait()

        def redeem() -> None:
            outcome = "success"
            try:
                with Session(self.engine) as db:
                    preview_bootstrap(raw_ticket, db=db)
            except HTTPException as exc:
                outcome = f"http_{exc.status_code}"
            except Exception as exc:
                outcome = f"error_{type(exc).__name__}:{exc}"
            with outcome_lock:
                outcomes.append(outcome)

        event.listen(self.engine, "before_cursor_execute", synchronize_claim)
        threads = [threading.Thread(target=redeem) for _ in range(2)]
        try:
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=20)
            self.assertTrue(
                all(not thread.is_alive() for thread in threads),
                "concurrent redemption workers did not finish",
            )
        finally:
            event.remove(self.engine, "before_cursor_execute", synchronize_claim)

        try:
            self.assertCountEqual(outcomes, ["success", "http_404"])
            with Session(self.engine) as verify:
                ticket = verify.get(PreviewTicket, ticket_id)
                self.assertIsNotNone(ticket)
                self.assertTrue(ticket.redeemed)
        finally:
            with Session(self.engine) as cleanup:
                ticket = cleanup.get(PreviewTicket, ticket_id)
                if ticket is not None:
                    cleanup.delete(ticket)
                gateway = cleanup.get(GatewayCredential, gateway_id)
                if gateway is not None:
                    cleanup.delete(gateway)
                revision = cleanup.query(SceneRevision).filter_by(scene_id=scene_id).one_or_none()
                if revision is not None:
                    cleanup.delete(revision)
                scene = cleanup.get(Scene, scene_id)
                if scene is not None:
                    cleanup.delete(scene)
                cleanup.commit()


if __name__ == "__main__":
    unittest.main()
