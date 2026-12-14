from __future__ import annotations

import os
import threading
import unittest
import uuid

from fastapi import HTTPException
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from backend.app.database import Base
from backend.app.models import Asset, OwnerAssetBlob, OwnerStorageUsage, Scene
from backend.app.services.asset_quota import register_asset


DATABASE_URL = os.getenv("TEST_DATABASE_URL", "")


@unittest.skipUnless(
    DATABASE_URL.startswith(("postgresql://", "postgresql+psycopg://")),
    "requires TEST_DATABASE_URL pointing to PostgreSQL",
)
class PostgreSQLOwnerQuotaConcurrencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.engine = create_engine(DATABASE_URL, pool_pre_ping=True)
        Base.metadata.create_all(cls.engine)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.engine.dispose()

    def test_concurrent_uploads_cannot_exceed_owner_quota(self) -> None:
        suffix = uuid.uuid4().hex
        owner_id = f"owner-quota-{suffix}"
        scene_ids = [f"scene-quota-a-{suffix}", f"scene-quota-b-{suffix}"]
        digests = ["a" * 63 + "1", "b" * 63 + "2"]

        with Session(self.engine) as setup:
            setup.add_all([
                Scene(id=scene_ids[0], owner_id=owner_id, title="Quota A"),
                Scene(id=scene_ids[1], owner_id=owner_id, title="Quota B"),
                OwnerStorageUsage(owner_id=owner_id, used_bytes=0, quota_bytes=100),
            ])
            setup.commit()

        both_at_lock = threading.Barrier(2, timeout=10)
        outcomes: list[str] = []
        outcome_lock = threading.Lock()

        def synchronize_lock(conn, cursor, statement, parameters, context, executemany):
            normalized = " ".join(statement.lower().split())
            if normalized.startswith("select owner_storage_usage"):
                both_at_lock.wait()

        def upload(index: int) -> None:
            outcome = "success"
            try:
                with Session(self.engine) as db:
                    register_asset(
                        db,
                        owner_id=owner_id,
                        scene_id=scene_ids[index],
                        asset_path=f"asset-{index}.glb",
                        sha256=digests[index],
                        size_bytes=60,
                        media_type="model/gltf-binary",
                    )
                    db.commit()
            except HTTPException as exc:
                outcome = f"http_{exc.status_code}"
            except Exception as exc:
                outcome = f"error_{type(exc).__name__}:{exc}"
            with outcome_lock:
                outcomes.append(outcome)

        event.listen(self.engine, "before_cursor_execute", synchronize_lock)
        threads = [threading.Thread(target=upload, args=(i,)) for i in range(2)]
        try:
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=25)
            self.assertTrue(
                all(not thread.is_alive() for thread in threads),
                "concurrent quota workers did not finish",
            )
        finally:
            event.remove(self.engine, "before_cursor_execute", synchronize_lock)

        try:
            self.assertCountEqual(outcomes, ["success", "http_413"])
            with Session(self.engine) as verify:
                usage = verify.get(OwnerStorageUsage, owner_id)
                self.assertIsNotNone(usage)
                self.assertEqual(usage.used_bytes, 60)
                self.assertEqual(
                    verify.query(OwnerAssetBlob).filter_by(owner_id=owner_id).count(), 1
                )
                self.assertEqual(
                    verify.query(Asset).filter(Asset.scene_id.in_(scene_ids)).count(), 1
                )
        finally:
            with Session(self.engine) as cleanup:
                cleanup.query(Asset).filter(Asset.scene_id.in_(scene_ids)).delete(
                    synchronize_session=False
                )
                cleanup.query(OwnerAssetBlob).filter_by(owner_id=owner_id).delete()
                cleanup.query(OwnerStorageUsage).filter_by(owner_id=owner_id).delete()
                cleanup.query(Scene).filter(Scene.id.in_(scene_ids)).delete(
                    synchronize_session=False
                )
                cleanup.commit()


if __name__ == "__main__":
    unittest.main()
