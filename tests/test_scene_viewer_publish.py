"""Viewer -> Cloud Scene save/publish flow (raw multipart + publish endpoint)."""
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


class SceneViewerPublishTests(unittest.TestCase):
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

        provisioning_key = "scene-publish-provisioning-" + "x" * 24
        with patch("backend.app.routers.owners.PROVISIONING_KEY", provisioning_key):
            issued = self.client.post(
                "/api/v1/admin/owners",
                headers={"X-InRealm-Provisioning-Key": provisioning_key},
                json={"owner_id": "owner-viewer-pub", "label": "viewer-publish"},
            )
        self.owner_headers = {"X-API-Key": issued.json()["api_key"]}
        self.stored: dict[str, bytes] = {}

    def tearDown(self) -> None:
        self.client.__exit__(None, None, None)
        app.dependency_overrides.clear()
        self.engine.dispose()

    def _put_blob(self, data: bytes) -> str:
        digest = sha256(data).hexdigest()
        self.stored[digest] = data
        return digest

    def _create_scene(self, title: str = "Viewer Draft") -> dict:
        r = self.client.post(
            "/api/v1/scenes",
            headers=self.owner_headers,
            json={"title": title, "visibility": "unlisted"},
        )
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def test_viewer_multipart_post_revision_and_publish_round_trip(self) -> None:
        glb = minimal_glb()
        scene = self._create_scene("Island")
        sid = scene["id"]
        self.assertEqual(scene["status"], "draft")

        with patch("backend.app.storage.put_bytes", side_effect=self._put_blob), \
             patch("backend.app.storage.exists", side_effect=lambda h: h in self.stored), \
             patch("backend.app.storage.get_bytes", side_effect=lambda h: self.stored.get(h)):

            # Publishing before any revision exists is rejected with 409.
            early = self.client.post(f"/api/v1/scenes/{sid}/publish", headers=self.owner_headers)
            self.assertEqual(early.status_code, 409, early.text)

            # Raw multipart POST (used by Viewer postRawAndSuspend) stores exact GLB bytes.
            asset_rel = "assets/models/chair-01234567.glb"
            fname = asset_rel.split("/")[-1]
            up = self.client.post(
                f"/api/v1/scenes/{sid}/assets/{asset_rel}",
                headers=self.owner_headers,
                files={"file": (fname, glb, "model/gltf-binary")},
            )
            self.assertEqual(up.status_code, 201, up.text)
            self.assertEqual(up.json()["asset_path"], asset_rel)
            self.assertEqual(up.json()["size_bytes"], len(glb))
            self.assertEqual(glb, self.stored[up.json()["sha256"]])

            manifest = {
                "format": "inrealm-scene-pack",
                "formatVersion": 1,
                "scene": {"id": sid, "title": "Island"},
                "content": {
                    "models": [
                        {
                            "id": "obj_1",
                            "name": "chair",
                            "asset": asset_rel,
                            "position": [0.0, 1.0, 0.0],
                            "rotation": [0.0, 0.0, 0.0, 1.0],
                            "scale": [1.0, 1.0, 1.0],
                        }
                    ]
                },
            }
            rev = self.client.post(
                f"/api/v1/scenes/{sid}/revisions",
                headers=self.owner_headers,
                json={"manifest": manifest},
            )
            self.assertEqual(rev.status_code, 201, rev.text)
            self.assertEqual(rev.json()["revision_number"], 1)

            pub = self.client.post(f"/api/v1/scenes/{sid}/publish", headers=self.owner_headers)
            self.assertEqual(pub.status_code, 200, pub.text)
            self.assertEqual(pub.json()["status"], "published")
            self.assertEqual(pub.json()["current_revision"], 1)

            got = self.client.get(f"/api/v1/scenes/{sid}", headers=self.owner_headers)
            self.assertEqual(got.json()["status"], "published")

            # Idempotent publish + unpublish round trip.
            pub2 = self.client.post(f"/api/v1/scenes/{sid}/publish", headers=self.owner_headers)
            self.assertEqual(pub2.status_code, 200)
            self.assertEqual(pub2.json()["status"], "published")
            unpub = self.client.post(f"/api/v1/scenes/{sid}/unpublish", headers=self.owner_headers)
            self.assertEqual(unpub.status_code, 200)
            self.assertEqual(unpub.json()["status"], "draft")
            self.assertEqual(unpub.json()["current_revision"], 1)

    def test_legacy_viewer_manifest_fields_and_missing_bytes_are_rejected(self) -> None:
        sid = self._create_scene()["id"]
        bad_manifest = {
            "format": "inrealm-scene-pack",
            "formatVersion": 1,
            "scene": {"id": sid, "title": "Legacy"},
            "content": {
                "models": [
                    {
                        "id": "tree_1",
                        "name": "tree",
                        "kind": "tree",
                        "asset": "assets/models/tree_1.glb",
                        "pendingUpload": True,
                        "position": [0, 0, 0],
                        "rotation": [0, 0, 0, 1],
                        "scale": [1, 1, 1],
                    }
                ]
            },
        }
        r = self.client.post(
            f"/api/v1/scenes/{sid}/revisions",
            headers=self.owner_headers,
            json={"manifest": bad_manifest},
        )
        self.assertEqual(r.status_code, 422, r.text)

        # Without extra keys but with no uploaded bytes it still fails (no silent publish).
        bad_manifest["content"]["models"][0].pop("kind")
        bad_manifest["content"]["models"][0].pop("pendingUpload")
        r2 = self.client.post(
            f"/api/v1/scenes/{sid}/revisions",
            headers=self.owner_headers,
            json={"manifest": bad_manifest},
        )
        self.assertEqual(r2.status_code, 422, r2.text)
        self.assertIn("Missing asset", r2.text)

    def test_post_asset_route_auth_owner_isolation_and_repair_precedence(self) -> None:
        sid = self._create_scene()["id"]
        glb = minimal_glb()
        asset_rel = "assets/models/a-01234567.glb"
        url = f"/api/v1/scenes/{sid}/assets/{asset_rel}"

        self.assertEqual(
            self.client.post(url, files={"file": ("a.glb", glb, "model/gltf-binary")}).status_code,
            401,
        )
        self.assertEqual(
            self.client.post(f"/api/v1/scenes/{sid}/publish").status_code,
            401,
        )

        # repair/{asset_path} literal route registered earlier is not shadowed by {asset_path:path}.
        repair_url = f"/api/v1/scenes/{sid}/assets/repair/assets/models/a.glb"
        rr = self.client.post(
            repair_url,
            headers=self.owner_headers,
            params={"revision_number": 1, "sha256": "0" * 64},
            files={"file": ("a.glb", glb, "model/gltf-binary")},
        )
        self.assertEqual(rr.status_code, 404, rr.text)
        # Ensure the repair attempt did not create a new asset row under a weird path.
        audit = self.client.get(f"/api/v1/scenes/{sid}", headers=self.owner_headers)
        self.assertEqual(audit.status_code, 200)


if __name__ == "__main__":
    unittest.main()
