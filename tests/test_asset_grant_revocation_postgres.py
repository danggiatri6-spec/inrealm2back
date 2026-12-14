from __future__ import annotations

import os
import threading
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session

from backend.app.database import Base
from backend.app.models import AssetGrant, GatewayCredential, RevisionAsset, Scene, SceneRevision
from backend.app.routers.preview import deliver_asset
from backend.app.security import hash_token


DATABASE_URL = os.getenv("TEST_DATABASE_URL", "")


@unittest.skipUnless(
    DATABASE_URL.startswith(("postgresql://", "postgresql+psycopg://")),
    "requires TEST_DATABASE_URL pointing to PostgreSQL",
)
class PostgreSQLGatewayRevocationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.engine = create_engine(DATABASE_URL, pool_pre_ping=True)
        Base.metadata.create_all(cls.engine)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.engine.dispose()

    def test_revoke_waits_for_inflight_delivery_then_blocks_future_delivery(self) -> None:
        suffix = uuid.uuid4().hex
        scene_id = f"scene-revoke-{suffix}"
        gateway_id = f"gateway-revoke-{suffix}"
        revision_number = 1
        raw_grant = f"grant-revoke-{suffix}"
        grant_id = f"ag-revoke-{suffix}"

        try:
            with Session(self.engine) as setup:
                setup.add(Scene(
                    id=scene_id,
                    owner_id="owner-revoke",
                    title="Revocation test",
                    visibility="unlisted",
                    status="published",
                    current_revision=revision_number,
                ))
                setup.add(GatewayCredential(
                    id=gateway_id,
                    owner_id="owner-revoke",
                    token_hash=hash_token(f"gateway-token-{suffix}"),
                    revoked=False,
                ))
                setup.flush()
                revision = SceneRevision(
                    scene_id=scene_id,
                    revision_number=revision_number,
                    manifest_json='{"format":"inrealm-scene-pack","formatVersion":1}',
                )
                setup.add(revision)
                setup.flush()
                revision_id = revision.id
                setup.add(RevisionAsset(
                    revision_id=revision_id,
                    asset_path=f"models/revoke-{suffix}.glb",
                    sha256="c" * 64,
                    size_bytes=5,
                    media_type="model/gltf-binary",
                ))
                setup.add(AssetGrant(
                    id=grant_id,
                    grant_hash=hash_token(raw_grant),
                    scene_id=scene_id,
                    revision_number=revision_number,
                    asset_path=f"models/revoke-{suffix}.glb",
                    sha256="c" * 64,
                    gateway_id=gateway_id,
                    expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                ))
                setup.commit()

            delivery_entered_storage = threading.Event()
            allow_delivery_to_finish = threading.Event()
            revoke_started = threading.Event()
            revoke_update_started = threading.Event()
            revoke_finished = threading.Event()
            delivery_result: list[bytes] = []
            thread_errors: list[str] = []

            def blocked_storage_read(digest: str) -> bytes:
                delivery_entered_storage.set()
                if not allow_delivery_to_finish.wait(timeout=15):
                    raise TimeoutError("test did not release the in-flight delivery")
                return b"asset"

            def deliver() -> None:
                try:
                    with Session(self.engine) as db:
                        response = deliver_asset(raw_grant, db=db)
                        delivery_result.append(response.body)
                except Exception as exc:
                    thread_errors.append(f"delivery: {type(exc).__name__}: {exc}")

            def revoke() -> None:
                try:
                    revoke_started.set()
                    with Session(self.engine) as db:
                        gateway = db.query(GatewayCredential).filter_by(id=gateway_id).one()
                        gateway.revoked = True
                        db.commit()
                except Exception as exc:
                    thread_errors.append(f"revoke: {type(exc).__name__}: {exc}")
                finally:
                    revoke_finished.set()

            def observe_gateway_update(conn, cursor, statement, parameters, context, executemany):
                if statement.lstrip().upper().startswith("UPDATE GATEWAY_CREDENTIALS"):
                    revoke_update_started.set()

            delivery_thread = threading.Thread(target=deliver)
            revoke_thread = threading.Thread(target=revoke)
            event.listen(self.engine, "before_cursor_execute", observe_gateway_update)
            try:
                with patch("backend.app.routers.preview.storage.get_bytes", side_effect=blocked_storage_read):
                    delivery_thread.start()
                    self.assertTrue(
                        delivery_entered_storage.wait(timeout=10),
                        "delivery did not reach storage after acquiring the gateway lock",
                    )
                    revoke_thread.start()
                    self.assertTrue(revoke_started.wait(timeout=5))
                    self.assertTrue(
                        revoke_update_started.wait(timeout=5),
                        "revoke did not reach its gateway UPDATE",
                    )
                    self.assertFalse(
                        revoke_finished.wait(timeout=0.5),
                        "gateway revoke completed while an authorized delivery still held its shared lock",
                    )
                    allow_delivery_to_finish.set()
                    delivery_thread.join(timeout=10)
                    revoke_thread.join(timeout=10)
            finally:
                event.remove(self.engine, "before_cursor_execute", observe_gateway_update)
                allow_delivery_to_finish.set()
                if delivery_thread.ident is not None:
                    delivery_thread.join(timeout=10)
                if revoke_thread.ident is not None:
                    revoke_thread.join(timeout=10)

            self.assertFalse(delivery_thread.is_alive(), "delivery worker did not finish")
            self.assertFalse(revoke_thread.is_alive(), "revoke worker did not finish")
            self.assertEqual(thread_errors, [])
            self.assertEqual(delivery_result, [b"asset"])
            self.assertTrue(revoke_finished.is_set())

            with Session(self.engine) as verify:
                with patch("backend.app.routers.preview.storage.get_bytes") as get_bytes:
                    with self.assertRaises(HTTPException) as ctx:
                        deliver_asset(raw_grant, db=verify)
                self.assertEqual(ctx.exception.status_code, 404)
                get_bytes.assert_not_called()
        finally:
            # Always remove only this test's rows, even when an assertion fails.
            # Scope RevisionAsset cleanup by the unique revision, never by a shared path.
            with Session(self.engine) as cleanup:
                revision_ids = select(SceneRevision.id).where(SceneRevision.scene_id == scene_id)
                cleanup.query(AssetGrant).filter_by(id=grant_id).delete(synchronize_session=False)
                cleanup.query(RevisionAsset).filter(
                    RevisionAsset.revision_id.in_(revision_ids)
                ).delete(synchronize_session=False)
                cleanup.query(SceneRevision).filter_by(scene_id=scene_id).delete(synchronize_session=False)
                cleanup.query(Scene).filter_by(id=scene_id).delete(synchronize_session=False)
                cleanup.query(GatewayCredential).filter_by(id=gateway_id).delete(synchronize_session=False)
                cleanup.commit()


if __name__ == "__main__":
    unittest.main()
