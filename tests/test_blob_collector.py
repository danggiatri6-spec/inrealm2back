from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.app.database import Base
from backend.app.models import Asset, BlobUploadIntent, RevisionAsset, Scene, SceneRevision
from backend.app.services.blob_collector import report_intent_backed_orphans


class ReportOnlyBlobCollectorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine)
        self.now = datetime(2026, 12, 10, tzinfo=timezone.utc)
        self.old = self.now - timedelta(days=10)
        self.db.add(Scene(id="scene-a", owner_id="owner-a", title="A"))
        self.db.commit()

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()

    def add_intent(self, digest: str, *, state: str = "failed", created=None) -> BlobUploadIntent:
        created_at = created or self.old
        intent = BlobUploadIntent(
            id=f"intent-{digest[:8]}",
            sha256=digest,
            owner_id="owner-a",
            scene_id="scene-a",
            asset_path="assets/models/a.glb",
            size_bytes=4,
            media_type="model/gltf-binary",
            state=state,
            created_at=created_at,
            updated_at=created_at,
            expires_at=created_at + timedelta(hours=24),
        )
        self.db.add(intent)
        self.db.commit()
        return intent

    def test_old_failed_unreferenced_blob_is_reported_not_deleted(self) -> None:
        import hashlib
        digest = hashlib.sha256(b"data").hexdigest()
        self.add_intent(digest)
        with patch("backend.app.services.blob_collector.storage.get_bytes", return_value=b"data") as read:
            result = report_intent_backed_orphans(self.db, now=self.now)
        self.assertEqual(result, [{
            "sha256": digest,
            "status": "orphan_candidate",
            "size_bytes": 4,
            "intent_count": 1,
            "grace_period_seconds": 604800,
        }])
        read.assert_called_once_with(digest)

    def test_asset_reference_prevents_candidate_report(self) -> None:
        digest = "b" * 64
        self.add_intent(digest)
        self.db.add(Asset(
            scene_id="scene-a", asset_path="a.glb", sha256=digest,
            size_bytes=4, media_type="model/gltf-binary",
        ))
        self.db.commit()
        with patch("backend.app.services.blob_collector.storage.get_bytes") as read:
            result = report_intent_backed_orphans(self.db, now=self.now)
        self.assertEqual(result, [{"sha256": digest, "status": "referenced"}])
        read.assert_not_called()

    def test_immutable_revision_reference_prevents_candidate_report(self) -> None:
        digest = "c" * 64
        self.add_intent(digest)
        revision = SceneRevision(
            scene_id="scene-a", revision_number=1,
            manifest_json='{"format":"inrealm-scene-pack","formatVersion":1}',
        )
        self.db.add(revision)
        self.db.flush()
        self.db.add(RevisionAsset(
            revision_id=revision.id, asset_path="a.glb", sha256=digest,
            size_bytes=4, media_type="model/gltf-binary",
        ))
        self.db.commit()
        with patch("backend.app.services.blob_collector.storage.get_bytes") as read:
            result = report_intent_backed_orphans(self.db, now=self.now)
        self.assertEqual(result, [{"sha256": digest, "status": "referenced"}])
        read.assert_not_called()

    def test_active_pending_intent_prevents_candidate_report(self) -> None:
        digest = "d" * 64
        self.add_intent(digest, state="pending", created=self.now - timedelta(hours=1))
        with patch("backend.app.services.blob_collector.storage.get_bytes") as read:
            result = report_intent_backed_orphans(self.db, now=self.now)
        self.assertEqual(result, [{"sha256": digest, "status": "active_intent"}])
        read.assert_not_called()

    def test_recent_failed_intent_obeys_grace_period(self) -> None:
        digest = "e" * 64
        self.add_intent(digest, state="failed", created=self.now - timedelta(days=2))
        with patch("backend.app.services.blob_collector.storage.get_bytes") as read:
            result = report_intent_backed_orphans(self.db, now=self.now)
        self.assertEqual(result, [{"sha256": digest, "status": "inside_grace_period"}])
        read.assert_not_called()

    def test_content_hash_mismatch_is_not_reported_as_orphan_candidate(self) -> None:
        digest = "1" * 64
        self.add_intent(digest)
        with patch("backend.app.services.blob_collector.storage.get_bytes", return_value=b"tampered"):
            result = report_intent_backed_orphans(self.db, now=self.now)
        self.assertEqual(result[0]["status"], "content_hash_mismatch")
        self.assertEqual(result[0]["actual_sha256"], __import__("hashlib").sha256(b"tampered").hexdigest())

    def test_after_digest_cursor_skips_earlier_digests(self) -> None:
        first, second = "2" * 64, "3" * 64
        self.add_intent(first)
        self.add_intent(second)
        with patch("backend.app.services.blob_collector.storage.get_bytes", return_value=b"x"):
            result = report_intent_backed_orphans(self.db, now=self.now, after_digest=first)
        self.assertEqual([entry["sha256"] for entry in result], [second])

    def test_expired_pending_intent_with_no_object_reports_missing_object(self) -> None:
        digest = "4" * 64
        self.add_intent(digest, state="pending")
        with patch("backend.app.services.blob_collector.storage.get_bytes", return_value=None) as read:
            result = report_intent_backed_orphans(self.db, now=self.now)
        self.assertEqual(result, [{"sha256": digest, "status": "object_missing"}])
        read.assert_called_once_with(digest)

    def test_expired_pending_intent_with_written_object_reports_review_candidate(self) -> None:
        import hashlib
        digest = hashlib.sha256(b"data").hexdigest()
        self.add_intent(digest, state="pending")
        with patch("backend.app.services.blob_collector.storage.get_bytes", return_value=b"data"):
            result = report_intent_backed_orphans(self.db, now=self.now)
        self.assertEqual(result[0]["status"], "orphan_candidate")

    def test_expired_stored_intent_with_live_asset_is_referenced(self) -> None:
        digest = "5" * 64
        self.add_intent(digest, state="stored")
        self.db.add(Asset(
            scene_id="scene-a", asset_path="a.glb", sha256=digest,
            size_bytes=4, media_type="model/gltf-binary",
        ))
        self.db.commit()
        with patch("backend.app.services.blob_collector.storage.get_bytes") as read:
            result = report_intent_backed_orphans(self.db, now=self.now)
        self.assertEqual(result, [{"sha256": digest, "status": "referenced"}])
        read.assert_not_called()

    def test_invalid_after_digest_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            report_intent_backed_orphans(self.db, now=self.now, after_digest="not-a-digest")

    def test_missing_object_is_reported_without_mutation(self) -> None:
        digest = "f" * 64
        self.add_intent(digest)
        with patch("backend.app.services.blob_collector.storage.get_bytes", return_value=None):
            result = report_intent_backed_orphans(self.db, now=self.now)
        self.assertEqual(result, [{"sha256": digest, "status": "object_missing"}])
        self.assertEqual(self.db.query(BlobUploadIntent).filter_by(sha256=digest).count(), 1)


if __name__ == "__main__":
    unittest.main()
