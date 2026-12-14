from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.app.database import Base
from backend.app.models import AssetGrant, GatewayCredential, RevisionAsset, Scene, SceneRevision
from backend.app.routers.preview import deliver_asset
from backend.app.security import hash_token


class AssetGrantDeliveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.session = Session(self.engine)
        self.raw_grant = "gr_test_asset_delivery_token"
        scene = Scene(id="scene-grant-a", owner_id="owner-a", title="Scene A", visibility="unlisted", status="published")
        self.session.add(scene)
        self.session.add(GatewayCredential(id="gateway-grant", owner_id="owner-a", token_hash="g" * 64))
        self.session.flush()
        revision = SceneRevision(
            scene_id=scene.id,
            revision_number=1,
            manifest_json='{"format":"inrealm-scene-pack","formatVersion":1}',
        )
        self.session.add(revision)
        self.session.flush()
        self.session.add(
            RevisionAsset(
                revision_id=revision.id,
                asset_path="models/a.glb",
                sha256="a" * 64,
                size_bytes=4,
                media_type="model/gltf-binary",
            )
        )
        self.session.add(
            AssetGrant(
                id="ag-test",
                grant_hash=hash_token(self.raw_grant),
                scene_id=scene.id,
                revision_number=1,
                asset_path="models/a.glb",
                sha256="a" * 64,
                gateway_id="gateway-grant",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            )
        )
        self.session.commit()

    def tearDown(self) -> None:
        self.session.close()
        self.engine.dispose()

    def test_expired_asset_grant_is_rejected(self) -> None:
        row = self.session.query(AssetGrant).filter_by(id="ag-test").one()
        row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        self.session.commit()

        with patch("backend.app.routers.preview.storage.get_bytes") as get_bytes:
            with self.assertRaises(HTTPException) as ctx:
                deliver_asset(self.raw_grant, db=self.session)
        self.assertEqual(ctx.exception.status_code, 404)
        get_bytes.assert_not_called()

    def test_grant_cannot_cross_scene_revision_scope(self) -> None:
        row = self.session.query(AssetGrant).filter_by(id="ag-test").one()
        row.scene_id = "scene-grant-b"
        self.session.commit()

        with patch(
            "backend.app.routers.preview.storage.get_bytes",
            return_value=b"data",
        ) as get_bytes:
            with self.assertRaises(HTTPException) as ctx:
                deliver_asset(self.raw_grant, db=self.session)
        self.assertEqual(ctx.exception.status_code, 404)
        get_bytes.assert_not_called()

    def test_grant_scope_must_match_revision_path_and_digest(self) -> None:
        row = self.session.query(AssetGrant).filter_by(id="ag-test").one()
        mismatches = (
            ("revision_number", 2),
            ("asset_path", "models/other.glb"),
            ("sha256", "b" * 64),
        )
        with patch(
            "backend.app.routers.preview.storage.get_bytes",
            return_value=b"data",
        ) as get_bytes:
            for field, value in mismatches:
                with self.subTest(field=field):
                    setattr(row, field, value)
                    self.session.commit()
                    with self.assertRaises(HTTPException) as ctx:
                        deliver_asset(self.raw_grant, db=self.session)
                    self.assertEqual(ctx.exception.status_code, 404)
        get_bytes.assert_not_called()

    def test_revoked_gateway_invalidates_existing_asset_grant(self) -> None:
        gateway = self.session.query(GatewayCredential).filter_by(id="gateway-grant").one()
        gateway.revoked = True
        self.session.commit()

        with patch("backend.app.routers.preview.storage.get_bytes") as get_bytes:
            with self.assertRaises(HTTPException) as ctx:
                deliver_asset(self.raw_grant, db=self.session)
        self.assertEqual(ctx.exception.status_code, 404)
        get_bytes.assert_not_called()

    def test_revoking_one_gateway_does_not_invalidate_another_gateways_grant(self) -> None:
        raw_other_grant = "gr_test_other_gateway_token"
        self.session.add(
            GatewayCredential(
                id="gateway-other",
                owner_id="owner-a",
                token_hash="h" * 64,
            )
        )
        self.session.add(
            AssetGrant(
                id="ag-other",
                grant_hash=hash_token(raw_other_grant),
                scene_id="scene-grant-a",
                revision_number=1,
                asset_path="models/a.glb",
                sha256="a" * 64,
                gateway_id="gateway-other",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            )
        )
        gateway = self.session.query(GatewayCredential).filter_by(id="gateway-grant").one()
        gateway.revoked = True
        self.session.commit()

        with patch(
            "backend.app.routers.preview.storage.get_bytes",
            return_value=b"other-gateway-asset",
        ) as get_bytes:
            response = deliver_asset(raw_other_grant, db=self.session)
        self.assertEqual(response.body, b"other-gateway-asset")
        get_bytes.assert_called_once_with("a" * 64)

    def test_private_or_unpublished_scene_invalidates_existing_grant(self) -> None:
        scene = self.session.query(Scene).filter_by(id="scene-grant-a").one()
        with patch("backend.app.routers.preview.storage.get_bytes") as get_bytes:
            for field, value in (("visibility", "private"), ("status", "draft")):
                with self.subTest(field=field):
                    scene.visibility = "unlisted"
                    scene.status = "published"
                    setattr(scene, field, value)
                    self.session.commit()
                    with self.assertRaises(HTTPException) as ctx:
                        deliver_asset(self.raw_grant, db=self.session)
                    self.assertEqual(ctx.exception.status_code, 404)
        get_bytes.assert_not_called()

    def test_valid_grant_delivers_only_its_revision_asset(self) -> None:
        with patch(
            "backend.app.routers.preview.storage.get_bytes",
            return_value=b"data",
        ):
            response = deliver_asset(self.raw_grant, db=self.session)
        self.assertEqual(response.body, b"data")
        self.assertEqual(response.media_type, "model/gltf-binary")
        self.assertEqual(response.headers["x-asset-sha256"], "a" * 64)
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")


if __name__ == "__main__":
    unittest.main()
