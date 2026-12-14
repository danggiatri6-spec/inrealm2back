from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.app.database import Base
from backend.app.models import BlobUploadIntent
from backend.app.services.upload_intents import (
    INTENT_TTL,
    build_upload_intent,
    transition_upload_intent,
)


class BlobUploadIntentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine)

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()

    def make_intent(self) -> BlobUploadIntent:
        now = datetime(2026, 12, 10, tzinfo=timezone.utc)
        intent = build_upload_intent(
            intent_id="upload-intent-1",
            sha256="a" * 64,
            owner_id="owner-a",
            scene_id="scene-a",
            asset_path="assets/models/a.glb",
            size_bytes=123,
            media_type="model/gltf-binary",
            now=now,
        )
        self.db.add(intent)
        self.db.commit()
        return intent

    def test_pending_intent_is_durable_with_bounded_expiry(self) -> None:
        intent = self.make_intent()
        self.db.expire_all()
        stored = self.db.get(BlobUploadIntent, intent.id)
        self.assertEqual(stored.state, "pending")
        self.assertEqual(stored.expires_at - stored.created_at, INTENT_TTL)

    def test_state_machine_uses_compare_and_swap(self) -> None:
        self.make_intent()
        self.assertTrue(transition_upload_intent(
            self.db, intent_id="upload-intent-1",
            expected_state="pending", next_state="stored",
        ))
        self.db.commit()
        self.assertFalse(transition_upload_intent(
            self.db, intent_id="upload-intent-1",
            expected_state="pending", next_state="stored",
        ))
        self.assertTrue(transition_upload_intent(
            self.db, intent_id="upload-intent-1",
            expected_state="stored", next_state="committed",
        ))
        self.db.commit()
        self.assertEqual(
            self.db.get(BlobUploadIntent, "upload-intent-1").state,
            "committed",
        )

    def test_terminal_states_cannot_be_reopened(self) -> None:
        self.make_intent()
        with self.assertRaises(ValueError):
            transition_upload_intent(
                self.db, intent_id="upload-intent-1",
                expected_state="committed", next_state="pending",
            )
        with self.assertRaises(ValueError):
            transition_upload_intent(
                self.db, intent_id="upload-intent-1",
                expected_state="pending", next_state="committed",
            )

    def test_invalid_digest_and_negative_size_are_rejected(self) -> None:
        args = dict(
            intent_id="bad", sha256="not-a-digest", owner_id="owner-a",
            scene_id="scene-a", asset_path="a.glb", size_bytes=1,
            media_type="model/gltf-binary",
        )
        with self.assertRaises(ValueError):
            build_upload_intent(**args)
        args["sha256"] = "b" * 64
        args["size_bytes"] = -1
        with self.assertRaises(ValueError):
            build_upload_intent(**args)


if __name__ == "__main__":
    unittest.main()
