from __future__ import annotations

import asyncio
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.app.database import Base
from backend.app.models import Asset, BlobUploadIntent, OwnerAssetBlob, OwnerStorageUsage, Scene
from backend.app.routers import scenes as scene_router
from backend.app.services import asset_quota


class OwnerAssetQuotaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine)
        self.db.add_all([
            Scene(id="scene-a", owner_id="owner-a", title="A"),
            Scene(id="scene-b", owner_id="owner-a", title="B"),
            Scene(id="scene-c", owner_id="owner-b", title="C"),
        ])
        self.db.commit()

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()

    def register(self, owner, scene, path, digest, size):
        return asset_quota.register_asset(
            self.db,
            owner_id=owner,
            scene_id=scene,
            asset_path=path,
            sha256=digest,
            size_bytes=size,
            media_type="model/gltf-binary",
        )

    def test_same_digest_is_charged_once_per_owner_across_scenes(self) -> None:
        digest = "a" * 64
        self.register("owner-a", "scene-a", "a.glb", digest, 100)
        self.db.commit()
        self.register("owner-a", "scene-b", "copy/a.glb", digest, 100)
        self.db.commit()

        usage = self.db.get(OwnerStorageUsage, "owner-a")
        self.assertEqual(usage.used_bytes, 100)
        self.assertEqual(self.db.query(OwnerAssetBlob).filter_by(owner_id="owner-a").count(), 1)
        self.assertEqual(self.db.query(Asset).filter(Asset.sha256 == digest).count(), 2)

    def test_identical_digest_is_charged_separately_to_different_owners(self) -> None:
        digest = "b" * 64
        self.register("owner-a", "scene-a", "a.glb", digest, 100)
        self.db.commit()
        self.register("owner-b", "scene-c", "a.glb", digest, 100)
        self.db.commit()

        self.assertEqual(self.db.get(OwnerStorageUsage, "owner-a").used_bytes, 100)
        self.assertEqual(self.db.get(OwnerStorageUsage, "owner-b").used_bytes, 100)

    def test_quota_rejection_does_not_insert_asset_or_charge_usage(self) -> None:
        digest = "c" * 64
        usage = OwnerStorageUsage(owner_id="owner-a", used_bytes=90, quota_bytes=100)
        self.db.add(usage)
        self.db.commit()

        with self.assertRaises(HTTPException) as ctx:
            self.register("owner-a", "scene-a", "large.glb", digest, 20)
        self.assertEqual(ctx.exception.status_code, 413)
        self.db.rollback()
        self.assertIsNone(self.db.get(OwnerAssetBlob, ("owner-a", digest)))
        self.assertEqual(self.db.query(Asset).filter_by(sha256=digest).count(), 0)
        self.assertEqual(self.db.get(OwnerStorageUsage, "owner-a").used_bytes, 90)

    def test_quota_rejection_does_not_write_to_object_storage(self) -> None:
        self.db.add(OwnerStorageUsage(owner_id="owner-a", used_bytes=90, quota_bytes=100))
        self.db.commit()

        class Upload:
            content_type = "model/gltf-binary"

            async def read(self, limit):
                return b"x" * 20

        with patch.object(scene_router.storage, "put_bytes") as put:
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(
                    scene_router.upload_asset(
                        "scene-a", "large.glb", "owner-a", self.db, Upload()
                    )
                )
        self.assertEqual(ctx.exception.status_code, 413)
        put.assert_not_called()
        self.assertEqual(self.db.get(OwnerStorageUsage, "owner-a").used_bytes, 90)
        intents = self.db.query(BlobUploadIntent).all()
        self.assertEqual(len(intents), 1)
        self.assertEqual(intents[0].state, "failed")

    def test_storage_failure_leaves_failed_intent_without_asset_reference(self) -> None:
        class Upload:
            content_type = "model/gltf-binary"

            async def read(self, limit):
                return b"storage-failure-payload"

        with patch.object(
            scene_router.storage, "put_bytes", side_effect=RuntimeError("object store unavailable")
        ) as put:
            with self.assertRaisesRegex(RuntimeError, "object store unavailable"):
                asyncio.run(
                    scene_router.upload_asset(
                        "scene-a", "failed.glb", "owner-a", self.db, Upload()
                    )
                )
        put.assert_called_once()
        intent = self.db.query(BlobUploadIntent).one()
        self.assertEqual(intent.state, "failed")
        self.assertEqual(self.db.query(Asset).count(), 0)
        usage = self.db.get(OwnerStorageUsage, "owner-a")
        self.assertIsNone(usage)

    def test_database_commit_failure_after_object_write_retains_failed_intent(self) -> None:
        class Upload:
            content_type = "model/gltf-binary"

            async def read(self, limit):
                return b"commit-failure-payload"

        original_commit = self.db.commit
        commit_calls = 0

        def fail_asset_commit_once():
            nonlocal commit_calls
            commit_calls += 1
            if commit_calls == 2:
                raise RuntimeError("simulated database commit failure")
            return original_commit()

        payload_digest = scene_router.storage.sha256_bytes(b"commit-failure-payload")
        with patch.object(
            scene_router.storage, "put_bytes", return_value=payload_digest
        ) as put, patch.object(self.db, "commit", side_effect=fail_asset_commit_once):
            with self.assertRaisesRegex(RuntimeError, "simulated database commit failure"):
                asyncio.run(
                    scene_router.upload_asset(
                        "scene-a", "commit-failed.glb", "owner-a", self.db, Upload()
                    )
                )

        put.assert_called_once()
        intent = self.db.query(BlobUploadIntent).one()
        self.assertEqual(intent.state, "failed")
        self.assertEqual(intent.sha256, payload_digest)
        self.assertEqual(self.db.query(Asset).filter_by(sha256=payload_digest).count(), 0)
        self.assertIsNone(self.db.get(OwnerStorageUsage, "owner-a"))

    def test_failure_after_asset_commit_keeps_stored_intent_and_live_reference(self) -> None:
        class Upload:
            content_type = "model/gltf-binary"

            async def read(self, limit):
                return b"finalize-failure-payload"

        original_commit = self.db.commit
        commit_calls = 0

        def fail_finalization_once():
            nonlocal commit_calls
            commit_calls += 1
            if commit_calls == 3:
                raise RuntimeError("simulated finalization failure")
            return original_commit()

        payload = b"finalize-failure-payload"
        digest = scene_router.storage.sha256_bytes(payload)
        with patch.object(
            scene_router.storage, "put_bytes", return_value=digest
        ), patch.object(self.db, "commit", side_effect=fail_finalization_once):
            with self.assertRaisesRegex(RuntimeError, "simulated finalization failure"):
                asyncio.run(
                    scene_router.upload_asset(
                        "scene-a", "finalize-failed.glb", "owner-a", self.db, Upload()
                    )
                )

        intent = self.db.query(BlobUploadIntent).one()
        self.assertEqual(intent.state, "stored")
        self.assertEqual(self.db.query(Asset).filter_by(sha256=digest).count(), 1)
        self.assertEqual(self.db.get(OwnerStorageUsage, "owner-a").used_bytes, len(payload))

    def test_existing_same_path_and_digest_is_idempotent(self) -> None:
        digest = "d" * 64
        self.assertTrue(self.register("owner-a", "scene-a", "same.glb", digest, 50))
        self.db.commit()
        self.assertFalse(self.register("owner-a", "scene-a", "same.glb", digest, 50))
        self.db.commit()
        self.assertEqual(self.db.get(OwnerStorageUsage, "owner-a").used_bytes, 50)
        self.assertEqual(self.db.query(Asset).filter_by(sha256=digest).count(), 1)


if __name__ == "__main__":
    unittest.main()
