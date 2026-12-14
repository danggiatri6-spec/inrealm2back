from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.app.database import Base
from backend.app.maintenance import prune_expired_ephemeral_records
from backend.app.models import AssetGrant, BlobUploadIntent, PreviewTicket


class EphemeralCleanupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.session = Session(self.engine)
        now = datetime.now(timezone.utc)
        self.session.add_all([
            PreviewTicket(
                id="pt-expired",
                ticket_hash="a" * 64,
                scene_id="scene-a",
                revision_number=1,
                avatar_id="avatar-a",
                gateway_id="gateway-a",
                expires_at=now - timedelta(seconds=1),
            ),
            PreviewTicket(
                id="pt-live",
                ticket_hash="b" * 64,
                scene_id="scene-a",
                revision_number=1,
                avatar_id="avatar-b",
                gateway_id="gateway-a",
                expires_at=now + timedelta(minutes=5),
            ),
            AssetGrant(
                id="ag-expired",
                grant_hash="c" * 64,
                scene_id="scene-a",
                revision_number=1,
                asset_path="models/a.glb",
                sha256="d" * 64,
                gateway_id="gateway-a",
                expires_at=now - timedelta(seconds=1),
            ),
            AssetGrant(
                id="ag-live",
                grant_hash="e" * 64,
                scene_id="scene-a",
                revision_number=1,
                asset_path="models/b.glb",
                sha256="f" * 64,
                gateway_id="gateway-a",
                expires_at=now + timedelta(minutes=5),
            ),
        ])
        self.session.commit()

    def tearDown(self) -> None:
        self.session.close()
        self.engine.dispose()

    def test_ephemeral_cleanup_never_prunes_upload_intents(self) -> None:
        old = datetime.now(timezone.utc) - timedelta(days=60)
        self.session.add(BlobUploadIntent(
            id="intent-expired", sha256="1" * 64, owner_id="owner-a",
            scene_id="scene-a", asset_path="a.glb", size_bytes=1,
            media_type="model/gltf-binary", state="failed",
            created_at=old, updated_at=old, expires_at=old,
        ))
        self.session.commit()
        prune_expired_ephemeral_records(self.session, now=datetime.now(timezone.utc))
        retained = self.session.get(BlobUploadIntent, "intent-expired")
        self.assertIsNotNone(retained)
        self.assertEqual(retained.state, "failed")

    def test_prunes_only_expired_ephemeral_records(self) -> None:
        result = prune_expired_ephemeral_records(
            self.session,
            now=datetime.now(timezone.utc),
        )
        self.assertEqual(result, {
            "preview_tickets_deleted": 1,
            "asset_grants_deleted": 1,
        })
        self.assertEqual(
            [row.id for row in self.session.query(PreviewTicket).all()],
            ["pt-live"],
        )
        self.assertEqual(
            [row.id for row in self.session.query(AssetGrant).all()],
            ["ag-live"],
        )


if __name__ == "__main__":
    unittest.main()
