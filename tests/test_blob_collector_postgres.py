from __future__ import annotations

import os
import threading
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.app.database import Base
from backend.app.models import Asset, BlobUploadIntent, Scene
from backend.app.services.blob_collector import report_intent_backed_orphans
from backend.app.services.digest_lock import digest_lock


DATABASE_URL = os.getenv("TEST_DATABASE_URL", "")


@unittest.skipUnless(
    DATABASE_URL.startswith(("postgresql://", "postgresql+psycopg://")),
    "requires TEST_DATABASE_URL pointing to PostgreSQL",
)
class PostgreSQLBlobCollectorRaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.engine = create_engine(DATABASE_URL, pool_size=5, max_overflow=0)
        Base.metadata.create_all(cls.engine)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.engine.dispose()

    def test_collector_waits_for_writer_then_observes_new_asset_reference(self) -> None:
        suffix = uuid.uuid4().hex
        digest = uuid.uuid4().hex + uuid.uuid4().hex
        scene_id = f"scene-blob-race-{suffix}"
        intent_id = f"intent-blob-race-{suffix}"
        old = datetime.now(timezone.utc) - timedelta(days=10)
        now = datetime.now(timezone.utc)
        with Session(self.engine) as setup:
            setup.add(Scene(id=scene_id, owner_id="owner-blob-race", title="Race"))
            setup.add(BlobUploadIntent(
                id=intent_id,
                sha256=digest,
                owner_id="owner-blob-race",
                scene_id=scene_id,
                asset_path="race.glb",
                size_bytes=4,
                media_type="model/gltf-binary",
                state="failed",
                created_at=old,
                updated_at=old,
                expires_at=old + timedelta(hours=24),
            ))
            setup.commit()

        writer_acquired = threading.Event()
        release_writer = threading.Event()
        collector_finished = threading.Event()
        results: list[list[dict]] = []
        errors: list[str] = []

        def writer() -> None:
            try:
                with digest_lock(digest, db_engine=self.engine):
                    writer_acquired.set()
                    if not release_writer.wait(timeout=15):
                        raise TimeoutError("writer lock was not released")
                    with Session(self.engine) as db:
                        db.add(Asset(
                            scene_id=scene_id,
                            asset_path="race.glb",
                            sha256=digest,
                            size_bytes=4,
                            media_type="model/gltf-binary",
                        ))
                        db.commit()
            except Exception as exc:
                errors.append(f"writer: {type(exc).__name__}: {exc}")

        def collector() -> None:
            try:
                with Session(self.engine) as db:
                    results.append(report_intent_backed_orphans(
                        db, now=now, grace_period=timedelta(days=7),
                    ))
            except Exception as exc:
                errors.append(f"collector: {type(exc).__name__}: {exc}")
            finally:
                collector_finished.set()

        writer_thread = threading.Thread(target=writer)
        collector_thread = threading.Thread(target=collector)
        try:
            writer_thread.start()
            self.assertTrue(writer_acquired.wait(timeout=5))
            with patch("backend.app.services.blob_collector.storage.get_bytes") as read:
                collector_thread.start()
                self.assertFalse(
                    collector_finished.wait(timeout=0.5),
                    "collector must wait while the writer holds the digest lock",
                )
                release_writer.set()
                writer_thread.join(timeout=10)
                collector_thread.join(timeout=10)
                self.assertTrue(collector_finished.is_set())
                self.assertEqual(results, [[{"sha256": digest, "status": "referenced"}]])
                read.assert_not_called()
            self.assertEqual(errors, [])
        finally:
            release_writer.set()
            writer_thread.join(timeout=10)
            if collector_thread.ident is not None:
                collector_thread.join(timeout=10)
            with Session(self.engine) as cleanup:
                cleanup.query(Asset).filter_by(scene_id=scene_id).delete(synchronize_session=False)
                cleanup.query(BlobUploadIntent).filter_by(id=intent_id).delete(synchronize_session=False)
                cleanup.query(Scene).filter_by(id=scene_id).delete(synchronize_session=False)
                cleanup.commit()


if __name__ == "__main__":
    unittest.main()
