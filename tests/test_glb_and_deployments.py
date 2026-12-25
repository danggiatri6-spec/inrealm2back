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
from backend.app.models import RegionBinding, SceneDeployment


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

            mismatched_target = self.client.post(
                "/api/v1/deployments",
                headers=self.owner_headers,
                json={
                    "scene_id": scene_id,
                    "gateway_id": gw["id"],
                    "region_name": "Unbound Region",
                    "region_corner": "<0, 0, 0>",
                },
            )
            self.assertEqual(mismatched_target.status_code, 409, mismatched_target.text)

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
                headers={"X-InRealm-Gateway": gw["token"], "X-InRealm-Deployment-Claim": claim_data["claim_token"]},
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

            # Terminal jobs cannot be retried or overwritten by a late Agent.
            retry_completed = self.client.post(
                f"/api/v1/deployments/{dep_id}/retry",
                headers=self.owner_headers,
            )
            self.assertEqual(retry_completed.status_code, 409, retry_completed.text)
            late_progress = self.client.post(
                f"/api/v1/sl/deployments/{dep_id}/progress",
                headers={"X-InRealm-Gateway": gw["token"], "X-InRealm-Deployment-Claim": claim_data["claim_token"]},
                json={
                    "status": "downloading",
                    "stage": "Late update",
                    "upload_progress": 100,
                    "deploy_progress": 100,
                },
            )
            self.assertEqual(late_progress.status_code, 409, late_progress.text)

            # Failed jobs may be retried, but queued jobs reject reports until
            # a fresh claim has moved them back into an active state.
            failed_dep = self.client.post(
                "/api/v1/deployments",
                headers=self.owner_headers,
                json={"scene_id": scene_id, "gateway_id": gw["id"]},
            )
            self.assertEqual(failed_dep.status_code, 201, failed_dep.text)
            failed_id = failed_dep.json()["id"]
            failed_claim = self.client.post(
                "/api/v1/sl/deployments/claim",
                headers={"X-InRealm-Gateway": gw["token"]},
            )
            self.assertEqual(failed_claim.status_code, 200, failed_claim.text)
            failed_claim_data = failed_claim.json()
            self.assertEqual(failed_claim_data["deployment"]["id"], failed_id)
            forward_progress = self.client.post(
                f"/api/v1/sl/deployments/{failed_id}/progress",
                headers={"X-InRealm-Gateway": gw["token"], "X-InRealm-Deployment-Claim": failed_claim_data["claim_token"]},
                json={
                    "status": "parsing",
                    "stage": "Parsing",
                    "upload_progress": 25,
                    "deploy_progress": 0,
                },
            )
            self.assertEqual(forward_progress.status_code, 200, forward_progress.text)
            backwards_progress = self.client.post(
                f"/api/v1/sl/deployments/{failed_id}/progress",
                headers={"X-InRealm-Gateway": gw["token"], "X-InRealm-Deployment-Claim": failed_claim_data["claim_token"]},
                json={
                    "status": "downloading",
                    "stage": "Backwards status",
                    "upload_progress": 25,
                    "deploy_progress": 0,
                },
            )
            self.assertEqual(backwards_progress.status_code, 409, backwards_progress.text)
            backwards_percent = self.client.post(
                f"/api/v1/sl/deployments/{failed_id}/progress",
                headers={"X-InRealm-Gateway": gw["token"], "X-InRealm-Deployment-Claim": failed_claim_data["claim_token"]},
                json={
                    "status": "parsing",
                    "stage": "Backwards percentage",
                    "upload_progress": 10,
                    "deploy_progress": 0,
                },
            )
            self.assertEqual(backwards_percent.status_code, 409, backwards_percent.text)

            failed_report = self.client.post(
                f"/api/v1/sl/deployments/{failed_id}/progress",
                headers={"X-InRealm-Gateway": gw["token"], "X-InRealm-Deployment-Claim": failed_claim_data["claim_token"]},
                json={
                    "status": "failed",
                    "stage": "Simulated failure",
                    "upload_progress": 25,
                    "deploy_progress": 0,
                    "error_message": "test failure",
                },
            )
            self.assertEqual(failed_report.status_code, 200, failed_report.text)
            self.assertEqual(failed_report.json()["status"], "failed")

            retried = self.client.post(
                f"/api/v1/deployments/{failed_id}/retry",
                headers=self.owner_headers,
            )
            self.assertEqual(retried.status_code, 200, retried.text)
            self.assertEqual(retried.json()["status"], "queued")
            stale_report = self.client.post(
                f"/api/v1/sl/deployments/{failed_id}/progress",
                headers={"X-InRealm-Gateway": gw["token"], "X-InRealm-Deployment-Claim": failed_claim_data["claim_token"]},
                json={
                    "status": "parsing",
                    "stage": "Stale worker report",
                    "upload_progress": 30,
                    "deploy_progress": 0,
                },
            )
            self.assertEqual(stale_report.status_code, 409, stale_report.text)

            # A retry receives a distinct execution credential. The old token
            # must remain invalid even after the new attempt has been claimed.
            retry_claim = self.client.post(
                "/api/v1/sl/deployments/claim",
                headers={"X-InRealm-Gateway": gw["token"]},
            )
            self.assertEqual(retry_claim.status_code, 200, retry_claim.text)
            retry_claim_data = retry_claim.json()
            self.assertEqual(retry_claim_data["deployment"]["id"], failed_id)
            self.assertNotEqual(
                retry_claim_data["claim_token"],
                failed_claim_data["claim_token"],
            )
            old_worker_report = self.client.post(
                f"/api/v1/sl/deployments/{failed_id}/progress",
                headers={
                    "X-InRealm-Gateway": gw["token"],
                    "X-InRealm-Deployment-Claim": failed_claim_data["claim_token"],
                },
                json={
                    "status": "parsing",
                    "stage": "Old worker",
                    "upload_progress": 30,
                    "deploy_progress": 0,
                },
            )
            self.assertEqual(old_worker_report.status_code, 409, old_worker_report.text)
            new_worker_report = self.client.post(
                f"/api/v1/sl/deployments/{failed_id}/progress",
                headers={
                    "X-InRealm-Gateway": gw["token"],
                    "X-InRealm-Deployment-Claim": retry_claim_data["claim_token"],
                },
                json={
                    "status": "parsing",
                    "stage": "New worker",
                    "upload_progress": 30,
                    "deploy_progress": 0,
                },
            )
            self.assertEqual(new_worker_report.status_code, 200, new_worker_report.text)

            # If the binding is revoked between queueing and claim, the claim
            # must abort and its newly minted per-attempt token must be erased.
            aborted_dep = self.client.post(
                "/api/v1/deployments",
                headers=self.owner_headers,
                json={"scene_id": scene_id, "gateway_id": gw["id"]},
            )
            self.assertEqual(aborted_dep.status_code, 201, aborted_dep.text)
            aborted_id = aborted_dep.json()["id"]
            with self.Session() as db:
                binding = db.query(RegionBinding).filter(
                    RegionBinding.gateway_id == gw["id"],
                    RegionBinding.scene_id == scene_id,
                ).one()
                binding.enabled = False
                db.commit()

            aborted_claim = self.client.post(
                "/api/v1/sl/deployments/claim",
                headers={"X-InRealm-Gateway": gw["token"]},
            )
            self.assertEqual(aborted_claim.status_code, 200, aborted_claim.text)
            self.assertIsNone(aborted_claim.json())
            with self.Session() as db:
                aborted_row = db.query(SceneDeployment).filter(
                    SceneDeployment.id == aborted_id,
                ).one()
                self.assertEqual(aborted_row.status, "failed")
                self.assertIsNone(aborted_row.claim_token_hash)


if __name__ == "__main__":
    unittest.main()
