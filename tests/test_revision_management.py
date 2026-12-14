from __future__ import annotations

import json
import struct
import unittest
from hashlib import sha256
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app.database import Base, get_db
from backend.app.main import app
from backend.app.models import Asset, RevisionAsset, Scene, SceneRevision


def minimal_glb() -> bytes:
    payload = json.dumps({"asset": {"version": "2.0"}}).encode("utf-8")
    payload += b" " * ((4 - len(payload) % 4) % 4)
    total = 12 + 8 + len(payload)
    return (
        b"glTF"
        + struct.pack("<II", 2, total)
        + struct.pack("<II", len(payload), 0x4E4F534A)
        + payload
    )


class RevisionManagementApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False, autocommit=False)

        def override_get_db():
            db = self.Session()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        self.client = TestClient(app)
        self.client.__enter__()
        self.provisioning_key = "revision-test-provisioning-" + "x" * 32
        with patch("backend.app.routers.owners.PROVISIONING_KEY", self.provisioning_key):
            issued = self.client.post(
                "/api/v1/admin/owners",
                headers={"X-InRealm-Provisioning-Key": self.provisioning_key},
                json={"owner_id": "revision-owner", "label": "revision tests"},
            )
        self.assertEqual(issued.status_code, 201, issued.text)
        self.owner_headers = {"X-API-Key": issued.json()["api_key"]}
        with patch("backend.app.routers.owners.PROVISIONING_KEY", self.provisioning_key):
            foreign = self.client.post(
                "/api/v1/admin/owners",
                headers={"X-InRealm-Provisioning-Key": self.provisioning_key},
                json={"owner_id": "revision-foreign", "label": "foreign tenant"},
            )
        self.assertEqual(foreign.status_code, 201, foreign.text)
        self.foreign_headers = {"X-API-Key": foreign.json()["api_key"]}
        created = self.client.post(
            "/api/v1/scenes",
            headers=self.owner_headers,
            json={"title": "Revision history"},
        )
        self.assertEqual(created.status_code, 201, created.text)
        self.scene_id = created.json()["id"]

        self.glb = minimal_glb()
        self.digest = sha256(self.glb).hexdigest()
        self.manifest_v1 = {
            "format": "inrealm-scene-pack",
            "formatVersion": 1,
            "scene": {"id": self.scene_id, "title": "Revision history"},
            "content": {"models": [{"id": "cube", "asset": "assets/models/cube.glb"}]},
        }
        self.manifest_v2 = {
            "format": "inrealm-scene-pack",
            "formatVersion": 1,
            "scene": {"id": self.scene_id, "title": "Revision history"},
            "content": {"models": []},
        }
        with self.Session() as db:
            scene = db.get(Scene, self.scene_id)
            scene.current_revision = 2
            first = SceneRevision(
                scene_id=self.scene_id,
                revision_number=1,
                manifest_json=json.dumps(self.manifest_v1),
            )
            second = SceneRevision(
                scene_id=self.scene_id,
                revision_number=2,
                manifest_json=json.dumps(self.manifest_v2),
            )
            db.add_all([first, second])
            db.flush()
            db.add(
                RevisionAsset(
                    revision_id=first.id,
                    asset_path="assets/models/cube.glb",
                    sha256=self.digest,
                    size_bytes=len(self.glb),
                    media_type="model/gltf-binary",
                )
            )
            db.commit()

    def tearDown(self) -> None:
        self.client.__exit__(None, None, None)
        app.dependency_overrides.clear()
        self.engine.dispose()

    def test_revision_history_is_newest_first_and_tenant_scoped(self) -> None:
        response = self.client.get(
            f"/api/v1/scenes/{self.scene_id}/revisions",
            headers=self.owner_headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            [row["revision_number"] for row in response.json()],
            [2, 1],
        )
        self.assertEqual(response.json()[1]["manifest"], self.manifest_v1)

        denied = self.client.get(
            f"/api/v1/scenes/{self.scene_id}/revisions",
            headers=self.foreign_headers,
        )
        self.assertEqual(denied.status_code, 404)

    def test_asset_inventory_reports_immutable_revision_references_and_unreferenced_uploads(self) -> None:
        unused_bytes = b"not-yet-published"
        unused_digest = sha256(unused_bytes).hexdigest()
        with self.Session() as db:
            db.add_all([
                Asset(
                    scene_id=self.scene_id,
                    asset_path="assets/models/cube.glb",
                    sha256=self.digest,
                    size_bytes=len(self.glb),
                    media_type="model/gltf-binary",
                ),
                Asset(
                    scene_id=self.scene_id,
                    asset_path="assets/textures/draft.png",
                    sha256=unused_digest,
                    size_bytes=len(unused_bytes),
                    media_type="image/png",
                ),
            ])
            db.commit()

        response = self.client.get(
            f"/api/v1/scenes/{self.scene_id}/assets",
            headers=self.owner_headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["total_assets"], 2)
        self.assertEqual(data["referenced_assets"], 1)
        self.assertEqual(data["unreferenced_assets"], 1)
        by_digest = {row["sha256"]: row for row in data["assets"]}
        self.assertEqual(by_digest[self.digest]["referenced_by_revisions"], [1])
        self.assertTrue(by_digest[self.digest]["referenced"])
        self.assertFalse(by_digest[self.digest]["current_revision_referenced"])
        self.assertEqual(by_digest[unused_digest]["referenced_by_revisions"], [])
        self.assertFalse(by_digest[unused_digest]["referenced"])

        foreign = self.client.get(
            f"/api/v1/scenes/{self.scene_id}/assets",
            headers=self.foreign_headers,
        )
        self.assertEqual(foreign.status_code, 404)

    def test_asset_inventory_reports_manifest_reference_without_current_revision_link(self) -> None:
        with self.Session() as db:
            current = (
                db.query(SceneRevision)
                .filter_by(scene_id=self.scene_id, revision_number=2)
                .one()
            )
            current.manifest_json = json.dumps(self.manifest_v1)
            db.commit()

        response = self.client.get(
            f"/api/v1/scenes/{self.scene_id}/assets",
            headers=self.owner_headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["current_revision"], 2)
        self.assertEqual(
            data["manifest_missing_revision_links"],
            ["assets/models/cube.glb"],
        )
        self.assertEqual(
            data["manifest_references"],
            [{
                "path": "assets/models/cube.glb",
                "sha256": None,
                "revision_linked": False,
                "upload_metadata_present": False,
            }],
        )

    def test_asset_inventory_matches_current_manifest_to_exact_revision_digest(self) -> None:
        with self.Session() as db:
            db.add(Asset(
                scene_id=self.scene_id,
                asset_path="assets/models/cube.glb",
                sha256=self.digest,
                size_bytes=len(self.glb),
                media_type="model/gltf-binary",
            ))
            current = (
                db.query(SceneRevision)
                .filter_by(scene_id=self.scene_id, revision_number=2)
                .one()
            )
            current.manifest_json = json.dumps(self.manifest_v1)
            db.flush()
            db.add(RevisionAsset(
                revision_id=current.id,
                asset_path="assets/models/cube.glb",
                sha256=self.digest,
                size_bytes=len(self.glb),
                media_type="model/gltf-binary",
            ))
            db.commit()

        response = self.client.get(
            f"/api/v1/scenes/{self.scene_id}/assets",
            headers=self.owner_headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["manifest_missing_revision_links"], [])
        self.assertEqual(data["manifest_missing_metadata_assets"], [])
        self.assertEqual(
            data["manifest_references"],
            [{
                "path": "assets/models/cube.glb",
                "sha256": self.digest,
                "revision_linked": True,
                "upload_metadata_present": True,
            }],
        )
        by_digest = {row["sha256"]: row for row in data["assets"]}
        self.assertTrue(by_digest[self.digest]["current_revision_referenced"])

    def test_asset_inventory_reports_missing_upload_metadata_for_manifest_revision_link(self) -> None:
        with self.Session() as db:
            current = (
                db.query(SceneRevision)
                .filter_by(scene_id=self.scene_id, revision_number=2)
                .one()
            )
            current.manifest_json = json.dumps(self.manifest_v1)
            db.flush()
            db.add(RevisionAsset(
                revision_id=current.id,
                asset_path="assets/models/cube.glb",
                sha256=self.digest,
                size_bytes=len(self.glb),
                media_type="model/gltf-binary",
            ))
            db.commit()

        response = self.client.get(
            f"/api/v1/scenes/{self.scene_id}/assets",
            headers=self.owner_headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["manifest_missing_revision_links"], [])
        self.assertEqual(
            data["manifest_missing_metadata_assets"],
            ["assets/models/cube.glb"],
        )
        self.assertEqual(
            data["manifest_references"][0]["revision_linked"],
            True,
        )
        self.assertFalse(data["manifest_references"][0]["upload_metadata_present"])

    def test_asset_inventory_includes_historical_link_even_without_asset_metadata_row(self) -> None:
        response = self.client.get(
            f"/api/v1/scenes/{self.scene_id}/assets",
            headers=self.owner_headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["total_assets"], 1)
        self.assertEqual(data["assets"][0]["path"], "assets/models/cube.glb")
        self.assertEqual(data["assets"][0]["referenced_by_revisions"], [1])
        self.assertIsNone(data["assets"][0]["uploaded_at"])

    def test_compare_reports_manifest_and_asset_changes(self) -> None:
        response = self.client.get(
            f"/api/v1/scenes/{self.scene_id}/revisions/1/compare/2",
            headers=self.owner_headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["from_revision"], 1)
        self.assertEqual(data["to_revision"], 2)
        self.assertTrue(data["manifest_changed_paths"])
        self.assertEqual(data["assets_added"], [])
        self.assertEqual(
            data["assets_removed"],
            [{
                "path": "assets/models/cube.glb",
                "from_sha256": self.digest,
                "to_sha256": None,
            }],
        )
        self.assertEqual(data["assets_changed"], [])

        foreign = self.client.get(
            f"/api/v1/scenes/{self.scene_id}/revisions/1/compare/2",
            headers=self.foreign_headers,
        )
        self.assertEqual(foreign.status_code, 404)

    def test_compare_rejects_same_revision_and_missing_revision(self) -> None:
        same = self.client.get(
            f"/api/v1/scenes/{self.scene_id}/revisions/1/compare/1",
            headers=self.owner_headers,
        )
        self.assertEqual(same.status_code, 422)
        missing = self.client.get(
            f"/api/v1/scenes/{self.scene_id}/revisions/1/compare/99",
            headers=self.owner_headers,
        )
        self.assertEqual(missing.status_code, 404)

    def test_restore_creates_new_revision_and_preserves_historical_asset_digest(self) -> None:
        with patch("backend.app.routers.scenes.storage.exists", return_value=True), patch(
            "backend.app.routers.scenes.storage.get_bytes",
            return_value=self.glb,
        ):
            restored = self.client.post(
                f"/api/v1/scenes/{self.scene_id}/revisions/1/restore",
                headers=self.owner_headers,
            )
        self.assertEqual(restored.status_code, 201, restored.text)
        self.assertEqual(restored.json()["revision_number"], 3)
        self.assertEqual(
            restored.json()["manifest"]["content"]["models"][0]["asset"],
            "assets/models/cube.glb",
        )

        with self.Session() as db:
            scene = db.get(Scene, self.scene_id)
            self.assertEqual(scene.current_revision, 3)
            revision = (
                db.query(SceneRevision)
                .filter_by(scene_id=self.scene_id, revision_number=3)
                .one()
            )
            links = db.query(RevisionAsset).filter_by(revision_id=revision.id).all()
            self.assertEqual(len(links), 1)
            self.assertEqual(links[0].sha256, self.digest)
            self.assertEqual(links[0].asset_path, "assets/models/cube.glb")

    def test_restore_returns_404_for_missing_revision(self) -> None:
        response = self.client.post(
            f"/api/v1/scenes/{self.scene_id}/revisions/999/restore",
            headers=self.owner_headers,
        )
        self.assertEqual(response.status_code, 404)


if __name__ == "__main__":
    unittest.main()
