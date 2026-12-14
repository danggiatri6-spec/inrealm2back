from __future__ import annotations

import asyncio
import hashlib
import io
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.datastructures import UploadFile

from backend.app.database import Base
from backend.app.models import Asset, BlobUploadIntent, OwnerAssetBlob, OwnerStorageUsage, Scene
from backend.app.routers import scenes


class SimulatedProcessExit(BaseException):
    """Bypass application exception handlers to model abrupt process termination."""


@contextmanager
def no_digest_lock(*args, **kwargs):
    yield


class UploadCrashWindowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False, autocommit=False)
        self.owner_id = "crash-window-owner"
        self.scene_id = "scene-crash-window"
        with self.Session() as db:
            db.add(Scene(id=self.scene_id, owner_id=self.owner_id, title="Crash window"))
            db.commit()

        self.payload = b"crash-window-glb-bytes"
        self.digest = hashlib.sha256(self.payload).hexdigest()
        self.asset_path = "assets/models/crash.glb"

    def tearDown(self) -> None:
        self.engine.dispose()

    def request_upload(self, db: Session):
        upload = UploadFile(
            filename="crash.glb",
            file=io.BytesIO(self.payload),
        )
        return asyncio.run(scenes.upload_asset(
            scene_id=self.scene_id,
            asset_path=self.asset_path,
            owner_id=self.owner_id,
            db=db,
            file=upload,
        ))

    def read_state(self):
        with self.Session() as db:
            intent = db.query(BlobUploadIntent).one()
            return {
                "intent_state": intent.state,
                "assets": db.query(Asset).count(),
                "owner_blobs": db.query(OwnerAssetBlob).count(),
                "usage": db.query(OwnerStorageUsage).one_or_none(),
            }

    def test_exit_after_pending_commit_before_object_write(self) -> None:
        db = self.Session()
        try:
            with patch.object(scenes, "digest_lock", no_digest_lock), patch.object(
                scenes.storage, "put_bytes", side_effect=SimulatedProcessExit()
            ):
                with self.assertRaises(SimulatedProcessExit):
                    self.request_upload(db)
        finally:
            # Closing a process-owned session rolls back any uncommitted work.
            db.close()

        state = self.read_state()
        self.assertEqual(state["intent_state"], "pending")
        self.assertEqual(state["assets"], 0)
        self.assertEqual(state["owner_blobs"], 0)
        self.assertIsNone(state["usage"])

    def test_exit_after_object_write_before_asset_quota_stored_commit(self) -> None:
        objects: dict[str, bytes] = {}

        def write_object(data: bytes) -> str:
            objects[hashlib.sha256(data).hexdigest()] = data
            return hashlib.sha256(data).hexdigest()

        original_commit = Session.commit
        commits = 0

        def crash_on_asset_commit(db):
            nonlocal commits
            commits += 1
            if commits == 2:
                raise SimulatedProcessExit()
            return original_commit(db)

        db = self.Session()
        try:
            with patch.object(scenes, "digest_lock", no_digest_lock), patch.object(
                scenes.storage, "put_bytes", side_effect=write_object
            ), patch.object(Session, "commit", crash_on_asset_commit):
                with self.assertRaises(SimulatedProcessExit):
                    self.request_upload(db)
        finally:
            db.close()

        state = self.read_state()
        self.assertIn(self.digest, objects)
        self.assertEqual(state["intent_state"], "pending")
        self.assertEqual(state["assets"], 0)
        self.assertEqual(state["owner_blobs"], 0)
        self.assertIsNone(state["usage"])

    def test_exit_after_asset_quota_and_stored_commit_before_finalization(self) -> None:
        objects: dict[str, bytes] = {}

        def write_object(data: bytes) -> str:
            objects[hashlib.sha256(data).hexdigest()] = data
            return hashlib.sha256(data).hexdigest()

        original_commit = Session.commit
        commits = 0

        def crash_before_finalization(db):
            nonlocal commits
            commits += 1
            if commits == 3:
                raise SimulatedProcessExit()
            return original_commit(db)

        db = self.Session()
        try:
            with patch.object(scenes, "digest_lock", no_digest_lock), patch.object(
                scenes.storage, "put_bytes", side_effect=write_object
            ), patch.object(Session, "commit", crash_before_finalization):
                with self.assertRaises(SimulatedProcessExit):
                    self.request_upload(db)
        finally:
            db.close()

        state = self.read_state()
        self.assertIn(self.digest, objects)
        self.assertEqual(state["intent_state"], "stored")
        self.assertEqual(state["assets"], 1)
        self.assertEqual(state["owner_blobs"], 1)
        self.assertEqual(state["usage"].used_bytes, len(self.payload))

    def test_storage_failure_marks_intent_failed_without_committing_asset_quota(self) -> None:
        db = self.Session()
        try:
            with patch.object(scenes, "digest_lock", no_digest_lock), patch.object(
                scenes.storage, "put_bytes",
                side_effect=OSError("simulated object-store failure"),
            ):
                with self.assertRaisesRegex(OSError, "simulated object-store failure"):
                    self.request_upload(db)
        finally:
            db.close()

        state = self.read_state()
        self.assertEqual(state["intent_state"], "failed")
        self.assertEqual(state["assets"], 0)
        self.assertEqual(state["owner_blobs"], 0)
        self.assertIsNone(state["usage"])

    def test_ambiguous_asset_commit_ack_keeps_stored_intent_and_live_references(self) -> None:
        objects: dict[str, bytes] = {}

        def write_object(data: bytes) -> str:
            objects[hashlib.sha256(data).hexdigest()] = data
            return hashlib.sha256(data).hexdigest()

        original_commit = Session.commit
        commits = 0

        def commit_then_lose_ack(db):
            nonlocal commits
            commits += 1
            result = original_commit(db)
            if commits == 2:
                raise SimulatedProcessExit()
            return result

        db = self.Session()
        try:
            with patch.object(scenes, "digest_lock", no_digest_lock), patch.object(
                scenes.storage, "put_bytes", side_effect=write_object
            ), patch.object(Session, "commit", commit_then_lose_ack):
                with self.assertRaises(SimulatedProcessExit):
                    self.request_upload(db)
        finally:
            db.close()

        state = self.read_state()
        self.assertIn(self.digest, objects)
        self.assertEqual(state["intent_state"], "stored")
        self.assertEqual(state["assets"], 1)
        self.assertEqual(state["owner_blobs"], 1)
        self.assertEqual(state["usage"].used_bytes, len(self.payload))


if __name__ == "__main__":
    unittest.main()
