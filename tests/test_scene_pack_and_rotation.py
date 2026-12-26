from __future__ import annotations

import io
import json
import struct
import unittest
import zipfile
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


class ScenePackAndGatewayRotationTests(unittest.TestCase):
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

        provisioning_key = "pack-test-provisioning-" + "x" * 32
        with patch("backend.app.routers.owners.PROVISIONING_KEY", provisioning_key):
            issued = self.client.post(
                "/api/v1/admin/owners",
                headers={"X-InRealm-Provisioning-Key": provisioning_key},
                json={"owner_id": "owner-pack", "label": "pack-tests"},
            )
        self.owner_headers = {"X-API-Key": issued.json()["api_key"]}

    def tearDown(self) -> None:
        self.client.__exit__(None, None, None)
        app.dependency_overrides.clear()
        self.engine.dispose()

    def test_pack_import_and_export_round_trip(self) -> None:
        glb = minimal_glb()
        manifest = {
            "format": "inrealm-scene-pack",
            "formatVersion": 1,
            "scene": {"id": "scene_original_external", "title": "Imported Retreat"},
            "content": {
                "models": [
                    {
                        "id": "chair",
                        "asset": "assets/models/chair.glb",
                        "position": [0, 0, 0],
                        "rotation": [0, 0, 0, 1],
                        "scale": [1, 1, 1],
                    }
                ]
            },
        }
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json", json.dumps(manifest))
            zf.writestr("assets/models/chair.glb", glb)

        stored: dict[str, bytes] = {}
        with patch(
            "backend.app.storage.put_bytes",
            side_effect=lambda d: stored.__setitem__(sha256(d).hexdigest(), d) or sha256(d).hexdigest(),
        ), patch(
            "backend.app.storage.get_bytes",
            side_effect=lambda h: stored.get(h),
        ):
            imp = self.client.post(
                "/api/v1/packs/import",
                headers=self.owner_headers,
                files={"file": ("retreat.inrealm", buf.getvalue(), "application/zip")},
            )
            self.assertEqual(imp.status_code, 201, imp.text)
            body = imp.json()
            new_scene_id = body["scene"]["id"]
            self.assertNotEqual(new_scene_id, "scene_original_external")
            self.assertEqual(body["scene"]["source_scene_id"], "scene_original_external")
            self.assertEqual(body["scene"]["status"], "draft")
            self.assertEqual(body["imported_assets"], 1)

            exp = self.client.get(
                f"/api/v1/scenes/{new_scene_id}/pack",
                headers=self.owner_headers,
            )
            self.assertEqual(exp.status_code, 200, exp.text)
            with zipfile.ZipFile(io.BytesIO(exp.content), "r") as zf_out:
                names = set(zf_out.namelist())
                self.assertEqual(names, {"manifest.json", "assets/models/chair.glb"})
                exported_manifest = json.loads(zf_out.read("manifest.json"))
                self.assertEqual(exported_manifest["scene"]["id"], new_scene_id)
                self.assertEqual(zf_out.read("assets/models/chair.glb"), glb)

    def test_scene_pack_v2_round_trip_preserves_imago_source_manifest(self) -> None:
        glb = minimal_glb()
        source_manifest = {
            "skyColor": "#78a9d2",
            "water": {"mode": "ocean", "levelY": 2, "waveHeight": 0.2},
            "primitives": [{"id": "tree-1", "type": "tree"}],
        }
        manifest = {
            "format": "inrealm-scene-pack",
            "formatVersion": 2,
            "scene": {"id": "imago-source-1", "title": "Imago Island"},
            "environment": {"skyColor": "#78a9d2"},
            "objects": {"optionalGlb": "objects/scene.glb"},
            "imago": {"sourceSceneId": "space-123", "sourceManifest": source_manifest},
        }
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("scene.json", json.dumps(manifest))
            zf.writestr("objects/scene.glb", glb)

        stored: dict[str, bytes] = {}
        with patch(
            "backend.app.storage.put_bytes",
            side_effect=lambda data: stored.__setitem__(sha256(data).hexdigest(), data) or sha256(data).hexdigest(),
        ), patch(
            "backend.app.storage.get_bytes",
            side_effect=lambda digest: stored.get(digest),
        ):
            imported = self.client.post(
                "/api/v1/packs/import",
                headers=self.owner_headers,
                files={"file": ("imago-scene.inrealm", buf.getvalue(), "application/zip")},
            )
            self.assertEqual(imported.status_code, 201, imported.text)
            scene_id = imported.json()["scene"]["id"]
            exported = self.client.get(
                f"/api/v1/scenes/{scene_id}/pack",
                headers=self.owner_headers,
            )
            self.assertEqual(exported.status_code, 200, exported.text)
            with zipfile.ZipFile(io.BytesIO(exported.content), "r") as archive:
                self.assertIn("scene.json", archive.namelist())
                self.assertNotIn("manifest.json", archive.namelist())
                restored = json.loads(archive.read("scene.json"))
                self.assertEqual(restored["formatVersion"], 2)
                self.assertEqual(restored["imago"]["sourceManifest"], source_manifest)
                self.assertEqual(archive.read("objects/scene.glb"), glb)

    def test_gateway_token_rotation_and_binding_region_update(self) -> None:
        gw = self.client.post(
            "/api/v1/gateways",
            headers=self.owner_headers,
            json={"label": "rotatable-gw"},
        ).json()
        old_token = gw["token"]

        scene = self.client.post(
            "/api/v1/scenes",
            headers=self.owner_headers,
            json={"title": "Rotated Scene", "visibility": "unlisted"},
        ).json()
        self.client.post(
            f"/api/v1/scenes/{scene['id']}/revisions",
            headers=self.owner_headers,
            json={
                "manifest": {
                    "format": "inrealm-scene-pack",
                    "formatVersion": 1,
                    "scene": {"id": scene["id"], "title": "Rotated Scene"},
                    "content": {"models": []},
                }
            },
        )
        self.client.patch(
            f"/api/v1/scenes/{scene['id']}",
            headers=self.owner_headers,
            json={"status": "published"},
        )

        binding = self.client.post(
            "/api/v1/bindings",
            headers=self.owner_headers,
            json={
                "gateway_id": gw["id"],
                "scene_id": scene["id"],
                "region_name": "Old Region",
                "region_corner": "<0, 0, 0>",
            },
        ).json()

        # Update binding region identity
        patched = self.client.patch(
            f"/api/v1/bindings/{binding['id']}",
            headers=self.owner_headers,
            json={"region_name": "New Region", "region_corner": "<256, 256, 0>"},
        )
        self.assertEqual(patched.status_code, 200)
        self.assertEqual(patched.json()["region_name"], "New Region")

        # Rotate gateway token
        rotated = self.client.post(
            f"/api/v1/gateways/{gw['id']}/rotate",
            headers=self.owner_headers,
        )
        self.assertEqual(rotated.status_code, 200)
        new_token = rotated.json()["token"]
        self.assertIsNotNone(new_token)
        self.assertNotEqual(new_token, old_token)

        # Old token must be rejected
        denied = self.client.post(
            "/api/v1/sl/region-presence",
            headers={"X-InRealm-Gateway": old_token},
            json={
                "region_name": "New Region",
                "region_corner": "<256, 256, 0>",
                "gateway_owner_id": "owner-pack",
                "avatar_id": "avatar-1",
            },
        )
        self.assertEqual(denied.status_code, 401)

        # New token must succeed and resolve updated region binding
        allowed = self.client.post(
            "/api/v1/sl/region-presence",
            headers={"X-InRealm-Gateway": new_token},
            json={
                "region_name": "New Region",
                "region_corner": "<256, 256, 0>",
                "gateway_owner_id": "owner-pack",
                "avatar_id": "avatar-1",
            },
        )
        self.assertEqual(allowed.status_code, 200, allowed.text)


if __name__ == "__main__":
    unittest.main()
