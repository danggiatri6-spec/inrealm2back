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


class GlbUploadAndDeploymentLifecycleTests(unittest.TestCase):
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

        provisioning_key = "deploy-test-provisioning-" + "x" * 32
        with patch("backend.app.routers.owners.PROVISIONING_KEY", provisioning_key):
            issued = self.client.post(
                "/api/v1/admin/owners",
                headers={"X-InRealm-Provisioning-Key": provisioning_key},
                json={"owner_id": "owner-deploy", "label": "deploy-tests"},
            )
        self.owner_headers = {"X-API-Key": issued.json()["api_key"]}

    def tearDown(self) -> None:
        self.client.__exit__(None, None, None)
        app.dependency_overrides.clear()
        self.engine.dispose()

    def test_glb_upload_publish_deploy_agent_claim_and_progress(self) -> None:
        scene = self.client.post(
            "/api/v1/scenes",
            headers=self.owner_headers,
            json={"title": "SL Native Showroom", "visibility": "unlisted"},
        ).json()
        scene_id = scene["id"]

        glb = minimal_glb()
        digest = sha256(glb).hexdigest()
        stored: dict[str, bytes] = {}
        with patch(
            "backend.app.storage.put_bytes",
            side_effect=lambda d: stored.__setitem__(sha256(d).hexdigest(), d) or sha256(d).hexdigest(),
        ), patch(
            "backend.app.storage.get_bytes",
            side_effect=lambda h: stored.get(h),
        ):
            rev = self.client.post(
                f"/api/v1/scenes/{scene_id}/glb",
                headers=self.owner_headers,
                files={"file": ("showroom.glb", glb, "model/gltf-binary")},
            )
            self.assertEqual(rev.status_code, 201, rev.text)
            self.assertEqual(rev.json()["revision_number"], 1)

            # Publish scene
            self.client.patch(
                f"/api/v1/scenes/{scene_id}",
                headers=self.owner_headers,
                json={"status": "published"},
            )

            # Create gateway & binding
            gw = self.client.post(
                "/api/v1/gateways",
                headers=self.owner_headers,
                json={"label": "hybrid-viewer-agent-1"},
            ).json()
            self.client.post(
                "/api/v1/bindings",
                headers=self.owner_headers,
                json={
                    "gateway_id": gw["id"],
                    "scene_id": scene_id,
                    "region_name": "InRealm Sandbox",
                    "region_corner": "<256, 256, 0>",
                },
            )

            # Trigger deployment from Owner Console
            dep = self.client.post(
                "/api/v1/deployments",
                headers=self.owner_headers,
                json={"scene_id": scene_id, "gateway_id": gw["id"]},
            )
            self.assertEqual(dep.status_code, 201, dep.text)
            dep_id = dep.json()["id"]
            self.assertEqual(dep.json()["status"], "queued")
            self.assertEqual(dep.json()["region_name"], "InRealm Sandbox")

            # SL Hybrid Viewer Agent claims deployment
            claim = self.client.post(
                "/api/v1/sl/deployments/claim",
                headers={"X-InRealm-Gateway": gw["token"]},
            )
            self.assertEqual(claim.status_code, 200, claim.text)
            claim_data = claim.json()
            self.assertEqual(claim_data["deployment"]["id"], dep_id)
            self.assertEqual(claim_data["glb_sha256"], digest)
            self.assertIn("/api/v1/delivery/assets/", claim_data["glb_download_url"])

            # Agent reports completion with SL object mapping
            prog = self.client.post(
                f"/api/v1/sl/deployments/{dep_id}/progress",
                headers={"X-InRealm-Gateway": gw["token"]},
                json={
                    "status": "completed",
                    "stage": "Deployment completed",
                    "upload_progress": 100,
                    "deploy_progress": 100,
                    "sl_object_count": 4,
                    "node_mappings": [
                        {
                            "source_node_id": "cube_red",
                            "mesh_asset_id": "00000000-0000-0000-0000-000000000011",
                            "material_asset_id": "00000000-0000-0000-0000-000000000021",
                            "sl_object_id": "00000000-0000-0000-0000-000000000031",
                            "transform": {"position": [1, 0, 22]},
                            "deployment_status": "rezzed",
                        }
                    ],
                },
            )
            self.assertEqual(prog.status_code, 200, prog.text)
            self.assertEqual(prog.json()["status"], "completed")
            self.assertEqual(prog.json()["sl_object_count"], 4)


if __name__ == "__main__":
    unittest.main()
