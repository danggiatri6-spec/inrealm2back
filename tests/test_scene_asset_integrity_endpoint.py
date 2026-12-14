from __future__ import annotations

import asyncio
import hashlib
import io
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from starlette.datastructures import UploadFile
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.app.database import Base
from backend.app.models import Asset, OwnerStorageUsage, RevisionAsset, Scene, SceneRevision
from backend.app.routers import scenes as scene_router
from backend.app.schemas import AssetIntegrityAuditIn



class InMemoryS3Body(io.BytesIO):
    def close(self):
        super().close()


class InMemoryS3:
    def __init__(self):
        self.objects = {}

    def put_object(self, Bucket, Key, Body, Metadata):
        self.objects[(Bucket, Key)] = bytes(Body)

    def get_object(self, Bucket, Key):
        key = (Bucket, Key)
        if key not in self.objects:
            from botocore.exceptions import ClientError
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": InMemoryS3Body(self.objects[key])}


class SceneAssetIntegrityEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine)
        self.db.add_all([
            Scene(id="scene-owner-a", owner_id="owner-a", title="A"),
            Scene(id="scene-owner-b", owner_id="owner-b", title="B"),
        ])
        self.db.flush()
        revision = SceneRevision(
            scene_id="scene-owner-a", revision_number=1,
            manifest_json='{"format":"inrealm-scene-pack","formatVersion":1}',
        )
        self.db.add(revision)
        self.db.flush()
        self.valid = b"valid referenced bytes"
        self.valid_digest = hashlib.sha256(self.valid).hexdigest()
        self.missing_digest = hashlib.sha256(b"missing object").hexdigest()
        self.db.add_all([
            Asset(scene_id="scene-owner-a", asset_path="assets/a.glb",
                  sha256=self.valid_digest, size_bytes=len(self.valid), media_type="model/gltf-binary"),
            RevisionAsset(revision_id=revision.id, asset_path="assets/a.glb",
                          sha256=self.valid_digest, size_bytes=len(self.valid), media_type="model/gltf-binary"),
            RevisionAsset(revision_id=revision.id, asset_path="assets/missing.glb",
                          sha256=self.missing_digest, size_bytes=14, media_type="model/gltf-binary"),
            OwnerStorageUsage(owner_id="owner-a", used_bytes=1234, quota_bytes=100000),
        ])
        self.db.commit()

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()

    def test_owner_scoped_audit_verifies_real_bytes_and_pages_digests(self) -> None:
        def reader(digest):
            return self.valid if digest == self.valid_digest else None

        with patch.object(scene_router, "check_rate_scopes") as rate, patch.object(
            scene_router.storage, "get_bytes", side_effect=reader
        ):
            result = scene_router.audit_scene_asset_integrity(
                "scene-owner-a", AssetIntegrityAuditIn(offset=0, limit=1), "owner-a", self.db
            )
        self.assertEqual(result.checked_count, 1)
        self.assertEqual(result.verified_count, 1)
        self.assertTrue(result.has_more)
        self.assertTrue(result.read_only)
        self.assertFalse(result.deletion_performed)
        self.assertEqual(result.assets[0].status, "verified")
        self.assertEqual(result.assets[0].paths, ["assets/a.glb"])
        rate.assert_called_once()

    def test_missing_object_is_reported_without_mutation(self) -> None:
        with patch.object(scene_router, "check_rate_scopes"), patch.object(
            scene_router.storage, "get_bytes", return_value=None
        ):
            result = scene_router.audit_scene_asset_integrity(
                "scene-owner-a", AssetIntegrityAuditIn(), "owner-a", self.db
            )
        self.assertEqual(result.missing_count, 2)
        self.assertTrue(all(item.status == "missing" for item in result.assets))
        self.assertFalse(result.deletion_performed)

    def test_other_owner_cannot_audit_scene_or_learn_its_digests(self) -> None:
        with patch.object(scene_router.storage, "get_bytes") as reader:
            with self.assertRaises(HTTPException) as ctx:
                scene_router.audit_scene_asset_integrity(
                    "scene-owner-a", AssetIntegrityAuditIn(), "owner-b", self.db
                )
        self.assertEqual(ctx.exception.status_code, 404)
        reader.assert_not_called()


    def test_repair_restores_only_exact_immutable_revision_bytes(self) -> None:
        from contextlib import nullcontext
        before_assets = self.db.query(Asset).count()
        before_links = self.db.query(RevisionAsset).count()
        repair_bytes = b"missing object"
        with patch.object(scene_router, "check_rate_scopes"), patch.object(
            scene_router, "digest_lock", return_value=nullcontext()
        ), patch.object(scene_router.storage, "put_bytes", return_value=self.missing_digest) as writer, patch.object(
            scene_router.storage, "get_bytes", return_value=repair_bytes
        ):
            result = asyncio.run(scene_router.repair_referenced_asset(
                "scene-owner-a", "assets/missing.glb", 1, self.missing_digest,
                "owner-a", self.db,
                UploadFile(filename="missing.glb", file=io.BytesIO(repair_bytes)),
            ))
        self.assertTrue(result.restored)
        self.assertFalse(result.history_modified)
        self.assertFalse(result.quota_modified)
        writer.assert_called_once_with(repair_bytes)
        self.assertEqual(self.db.query(Asset).count(), before_assets)
        self.assertEqual(self.db.query(RevisionAsset).count(), before_links)

    def test_repair_rejects_bytes_that_do_not_match_revision_digest(self) -> None:
        from contextlib import nullcontext
        with patch.object(scene_router, "check_rate_scopes"), patch.object(
            scene_router, "digest_lock", return_value=nullcontext()
        ), patch.object(scene_router.storage, "put_bytes") as writer:
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(scene_router.repair_referenced_asset(
                    "scene-owner-a", "assets/missing.glb", 1, self.missing_digest,
                    "owner-a", self.db,
                    UploadFile(filename="wrong.glb", file=io.BytesIO(b"wrong bytes")),
                ))
        self.assertEqual(ctx.exception.status_code, 422)
        writer.assert_not_called()

    def test_repair_cannot_target_another_owners_scene(self) -> None:
        with patch.object(scene_router.storage, "put_bytes") as writer:
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(scene_router.repair_referenced_asset(
                    "scene-owner-a", "assets/missing.glb", 1, self.missing_digest,
                    "owner-b", self.db,
                    UploadFile(filename="missing.glb", file=io.BytesIO(self.valid)),
                ))
        self.assertEqual(ctx.exception.status_code, 404)
        writer.assert_not_called()


    def test_repair_returns_service_unavailable_when_storage_write_fails(self) -> None:
        from contextlib import nullcontext
        repair_bytes = b"missing object"
        with patch.object(scene_router, "check_rate_scopes"), patch.object(
            scene_router, "digest_lock", return_value=nullcontext()
        ), patch.object(scene_router.storage, "put_bytes", side_effect=RuntimeError("private provider detail")):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(scene_router.repair_referenced_asset(
                    "scene-owner-a", "assets/missing.glb", 1, self.missing_digest,
                    "owner-a", self.db,
                    UploadFile(filename="missing.glb", file=io.BytesIO(repair_bytes)),
                ))
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertNotIn("private provider detail", str(ctx.exception.detail))

    def test_repair_returns_service_unavailable_when_readback_is_not_verified(self) -> None:
        from contextlib import nullcontext
        repair_bytes = b"missing object"
        with patch.object(scene_router, "check_rate_scopes"), patch.object(
            scene_router, "digest_lock", return_value=nullcontext()
        ), patch.object(scene_router.storage, "put_bytes", return_value=self.missing_digest), patch.object(
            scene_router.storage, "get_bytes", return_value=b"corrupted after write"
        ):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(scene_router.repair_referenced_asset(
                    "scene-owner-a", "assets/missing.glb", 1, self.missing_digest,
                    "owner-a", self.db,
                    UploadFile(filename="missing.glb", file=io.BytesIO(repair_bytes)),
                ))
        self.assertEqual(ctx.exception.status_code, 503)




    def test_repair_rejects_invalid_path(self) -> None:
        with patch.object(scene_router.storage, "put_bytes") as writer:
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(scene_router.repair_referenced_asset(
                    "scene-owner-a", "../escape.glb", 1, self.missing_digest,
                    "owner-a", self.db,
                    UploadFile(filename="bad.glb", file=io.BytesIO(b"missing object")),
                ))
        self.assertEqual(ctx.exception.status_code, 400)
        writer.assert_not_called()

    def test_repair_rejects_missing_revision_reference(self) -> None:
        with patch.object(scene_router.storage, "put_bytes") as writer:
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(scene_router.repair_referenced_asset(
                    "scene-owner-a", "assets/missing.glb", 99, self.missing_digest,
                    "owner-a", self.db,
                    UploadFile(filename="missing.glb", file=io.BytesIO(b"missing object")),
                ))
        self.assertEqual(ctx.exception.status_code, 404)
        writer.assert_not_called()


    def test_repair_fails_closed_when_readback_is_missing(self) -> None:
        from contextlib import nullcontext
        repair_bytes = b"missing object"
        with patch.object(scene_router, "check_rate_scopes"), patch.object(
            scene_router, "digest_lock", return_value=nullcontext()
        ), patch.object(
            scene_router.storage, "put_bytes", return_value=self.missing_digest
        ), patch.object(scene_router.storage, "get_bytes", return_value=None):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(scene_router.repair_referenced_asset(
                    "scene-owner-a", "assets/missing.glb", 1, self.missing_digest,
                    "owner-a", self.db,
                    UploadFile(filename="missing.glb", file=io.BytesIO(repair_bytes)),
                ))
        self.assertEqual(ctx.exception.status_code, 503)

    def test_repair_does_not_change_scene_history_or_quota(self) -> None:
        from contextlib import nullcontext
        scene = self.db.query(Scene).filter(Scene.id == "scene-owner-a").one()
        revision = self.db.query(SceneRevision).filter(
            SceneRevision.scene_id == scene.id,
            SceneRevision.revision_number == 1,
        ).one()
        usage = self.db.query(OwnerStorageUsage).filter(
            OwnerStorageUsage.owner_id == "owner-a"
        ).one()
        before = (
            scene.current_revision, revision.manifest_json,
            self.db.query(Asset).count(), self.db.query(RevisionAsset).count(),
            usage.used_bytes, usage.quota_bytes,
        )
        repair_bytes = b"missing object"
        with patch.object(scene_router, "check_rate_scopes"), patch.object(
            scene_router, "digest_lock", return_value=nullcontext()
        ), patch.object(
            scene_router.storage, "put_bytes", return_value=self.missing_digest
        ), patch.object(scene_router.storage, "get_bytes", return_value=repair_bytes):
            result = asyncio.run(scene_router.repair_referenced_asset(
                "scene-owner-a", "assets/missing.glb", 1, self.missing_digest,
                "owner-a", self.db,
                UploadFile(filename="missing.glb", file=io.BytesIO(repair_bytes)),
            ))
        self.assertFalse(result.history_modified)
        self.assertFalse(result.quota_modified)
        self.db.expire_all()
        scene = self.db.query(Scene).filter(Scene.id == "scene-owner-a").one()
        revision = self.db.query(SceneRevision).filter(
            SceneRevision.scene_id == scene.id,
            SceneRevision.revision_number == 1,
        ).one()
        usage = self.db.query(OwnerStorageUsage).filter(
            OwnerStorageUsage.owner_id == "owner-a"
        ).one()
        after = (
            scene.current_revision, revision.manifest_json,
            self.db.query(Asset).count(), self.db.query(RevisionAsset).count(),
            usage.used_bytes, usage.quota_bytes,
        )
        self.assertEqual(after, before)


    def test_repair_uses_content_addressed_s3_adapter_end_to_end(self) -> None:
        fake_s3 = InMemoryS3()
        repair_bytes = b"missing object"
        with patch.object(scene_router, "check_rate_scopes"), patch.object(
            scene_router.storage, "STORAGE_BACKEND", "s3"
        ), patch.object(
            scene_router.storage, "S3_BUCKET", "inrealm-repair-test"
        ), patch.object(
            scene_router.storage, "_get_s3_client", return_value=fake_s3
        ):
            result = asyncio.run(scene_router.repair_referenced_asset(
                "scene-owner-a", "assets/missing.glb", 1, self.missing_digest,
                "owner-a", self.db,
                UploadFile(filename="missing.glb", file=io.BytesIO(repair_bytes)),
            ))
            self.assertEqual(
                scene_router.storage.get_bytes(self.missing_digest), repair_bytes
            )
        self.assertTrue(result.restored)
        self.assertEqual(result.sha256, self.missing_digest)
        self.assertEqual(result.size_bytes, len(repair_bytes))
        self.assertEqual(
            fake_s3.objects[("inrealm-repair-test", scene_router.storage.storage_key(self.missing_digest))],
            repair_bytes,
        )

if __name__ == "__main__":
    unittest.main()
