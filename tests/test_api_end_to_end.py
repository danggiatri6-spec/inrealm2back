from __future__ import annotations

import json
import struct
import unittest
from unittest.mock import patch
from contextlib import ExitStack
from hashlib import sha256
from urllib.parse import urlparse

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app.database import Base, get_db
from backend.app.main import app
from backend.app.models import BlobUploadIntent, PreviewTicket
from backend.app.services.digest_lock import DigestLockUnavailable


def minimal_glb(document: dict | None = None) -> bytes:
    payload = json.dumps(document or {"asset": {"version": "2.0"}}).encode("utf-8")
    payload += b" " * ((4 - len(payload) % 4) % 4)
    total = 12 + 8 + len(payload)
    return (
        b"glTF"
        + struct.pack("<II", 2, total)
        + struct.pack("<II", len(payload), 0x4E4F534A)
        + payload
    )


class CloudApiEndToEndTests(unittest.TestCase):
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

    def tearDown(self) -> None:
        self.client.__exit__(None, None, None)
        app.dependency_overrides.clear()
        self.engine.dispose()

    def test_owner_to_sl_preview_flow_and_credential_revocation(self) -> None:
        provisioning_key = "test-provisioning-key-" + "x" * 32
        with patch("backend.app.routers.owners.PROVISIONING_KEY", provisioning_key):
            issued = self.client.post(
                "/api/v1/admin/owners",
                headers={"X-InRealm-Provisioning-Key": provisioning_key},
                json={"owner_id": "owner-e2e", "label": "integration"},
            )
        self.assertEqual(issued.status_code, 201, issued.text)
        owner_key = issued.json()["api_key"]
        owner_headers = {"X-API-Key": owner_key}

        created = self.client.post(
            "/api/v1/scenes",
            headers=owner_headers,
            json={"title": "E2E Scene", "visibility": "public"},
        )
        self.assertEqual(created.status_code, 201, created.text)
        scene_id = created.json()["id"]

        # Digest lock contention is surfaced as a retryable 503 and must not
        # create an upload intent or touch object storage.
        with patch(
            "backend.app.routers.scenes.digest_lock",
            side_effect=DigestLockUnavailable("busy"),
        ), patch("backend.app.routers.scenes.storage.put_bytes") as busy_put:
            busy_upload = self.client.put(
                f"/api/v1/scenes/{scene_id}/assets/assets/models/busy.glb",
                headers=owner_headers,
                files={"file": ("busy.glb", b"busy", "model/gltf-binary")},
            )
        self.assertEqual(busy_upload.status_code, 503, busy_upload.text)
        self.assertEqual(busy_upload.headers.get("retry-after"), "1")
        busy_put.assert_not_called()

        gateway_response = self.client.post(
            "/api/v1/gateways",
            headers=owner_headers,
            json={"label": "E2E SL gateway"},
        )
        self.assertEqual(gateway_response.status_code, 201, gateway_response.text)
        gateway = gateway_response.json()

        binding = self.client.post(
            "/api/v1/bindings",
            headers=owner_headers,
            json={
                "gateway_id": gateway["id"],
                "scene_id": scene_id,
                "region_name": "E2E Region",
                "region_corner": "<0, 0, 0>",
                "enabled": True,
            },
        )
        self.assertEqual(binding.status_code, 201, binding.text)

        asset_bytes = minimal_glb()
        stored: dict[str, bytes] = {}
        with ExitStack() as stack:
            stack.enter_context(patch(
                "backend.app.storage.put_bytes",
                side_effect=lambda data: (
                    stored.__setitem__(sha256(data).hexdigest(), data)
                    or sha256(data).hexdigest()
                ),
            ))
            stack.enter_context(patch(
                "backend.app.storage.get_bytes",
                side_effect=lambda digest: stored.get(digest),
            ))
            stack.enter_context(patch(
                "backend.app.routers.preview.PUBLIC_BASE_URL",
                "https://cloud.example.test",
            ))
            upload = self.client.put(
                f"/api/v1/scenes/{scene_id}/assets/assets/models/cube.glb",
                headers=owner_headers,
                files={"file": ("cube.glb", asset_bytes, "model/gltf-binary")},
            )
            self.assertEqual(upload.status_code, 200, upload.text)
            digest = sha256(asset_bytes).hexdigest()
            self.assertEqual(upload.json()["sha256"], digest)
            with self.Session() as db:
                intent = db.query(BlobUploadIntent).filter_by(sha256=digest).one()
                self.assertEqual(intent.state, "committed")
                self.assertEqual(intent.owner_id, "owner-e2e")
                self.assertEqual(intent.scene_id, scene_id)

            with patch("backend.app.routers.scenes.MAX_ASSET_BYTES", 4), patch(
                "backend.app.storage.put_bytes"
            ) as put_oversized:
                oversized = self.client.put(
                    f"/api/v1/scenes/{scene_id}/assets/assets/models/too-large.glb",
                    headers=owner_headers,
                    files={"file": ("too-large.glb", b"12345", "model/gltf-binary")},
                )
                self.assertEqual(oversized.status_code, 413, oversized.text)
                put_oversized.assert_not_called()

            # Direct API uploads must not bypass the Scene Pack rule
            # that glTF buffers/images cannot reference arbitrary external URLs.
            external_gltf = json.dumps({
                "asset": {"version": "2.0"},
                "buffers": [{"uri": "https://untrusted.example/payload.bin"}],
            }).encode("utf-8")
            external_upload = self.client.put(
                f"/api/v1/scenes/{scene_id}/assets/assets/models/external.gltf",
                headers=owner_headers,
                files={"file": ("external.gltf", external_gltf, "model/gltf+json")},
            )
            self.assertEqual(external_upload.status_code, 200, external_upload.text)
            external_manifest = {
                "format": "inrealm-scene-pack",
                "formatVersion": 1,
                "scene": {"id": scene_id, "title": "E2E Scene"},
                "content": {"models": [{
                    "id": "external",
                    "asset": "assets/models/external.gltf",
                }]},
            }
            with patch("backend.app.storage.exists", return_value=True):
                rejected_revision = self.client.post(
                    f"/api/v1/scenes/{scene_id}/revisions",
                    headers=owner_headers,
                    json={"manifest": external_manifest},
                )
            self.assertEqual(rejected_revision.status_code, 422, rejected_revision.text)

            manifest = {
                "format": "inrealm-scene-pack",
                "formatVersion": 1,
                "scene": {"id": scene_id, "title": "E2E Scene"},
                "content": {"models": [{"id": "cube", "asset": "assets/models/cube.glb"}]},
            }
            with patch("backend.app.storage.exists", return_value=True):
                revision = self.client.post(
                    f"/api/v1/scenes/{scene_id}/revisions",
                    headers=owner_headers,
                    json={"manifest": manifest},
                )
        self.assertEqual(revision.status_code, 201, revision.text)

        submitted = self.client.post(
            f"/api/v1/scenes/{scene_id}/submit-review",
            headers=owner_headers,
        )
        self.assertEqual(submitted.status_code, 200, submitted.text)
        self.assertEqual(submitted.json()["status"], "pending_review")
        owner_publish_attempt = self.client.patch(
            f"/api/v1/scenes/{scene_id}",
            headers=owner_headers,
            json={"status": "published"},
        )
        self.assertEqual(owner_publish_attempt.status_code, 422, owner_publish_attempt.text)
        with patch("backend.app.routers.owners.PROVISIONING_KEY", provisioning_key):
            review_queue = self.client.get(
                "/api/v1/scenes/admin/pending-review",
                headers={"X-InRealm-Provisioning-Key": provisioning_key},
            )
            self.assertEqual(review_queue.status_code, 200, review_queue.text)
            self.assertIn(scene_id, [row["id"] for row in review_queue.json()])
            approved = self.client.post(
                f"/api/v1/scenes/admin/{scene_id}/approve",
                headers={"X-InRealm-Provisioning-Key": provisioning_key},
            )
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertEqual(approved.json()["status"], "published")

        presence = self.client.post(
            "/api/v1/sl/region-presence",
            headers={"X-InRealm-Gateway": gateway["token"]},
            json={
                "region_name": "E2E Region",
                "region_corner": "<0, 0, 0>",
                "gateway_owner_id": "owner-e2e",
                "avatar_id": "avatar-e2e",
            },
        )
        self.assertEqual(presence.status_code, 200, presence.text)
        with self.Session() as db:
            stored_ticket = db.query(PreviewTicket).one()
            self.assertEqual(
                stored_ticket.avatar_id,
                sha256(b"avatar-e2e").hexdigest(),
            )
        preview_url = urlparse(presence.json()["url"])
        ticket = preview_url.path.rstrip("/").split("/")[-1]
        self.assertTrue(ticket)

        with ExitStack() as stack:
            stack.enter_context(patch(
                "backend.app.storage.get_bytes",
                side_effect=lambda digest: stored.get(digest),
            ))
            stack.enter_context(patch(
                "backend.app.routers.preview.PUBLIC_BASE_URL",
                "https://cloud.example.test",
            ))
            bootstrap = self.client.get(f"/api/v1/preview/{ticket}")
            self.assertEqual(bootstrap.status_code, 200, bootstrap.text)
            self.assertEqual(bootstrap.json()["scene_id"], scene_id)
            self.assertEqual(bootstrap.json()["revision_number"], 1)
            self.assertEqual(
                bootstrap.json()["manifest"]["content"]["models"][0]["asset"],
                "assets/models/cube.glb",
            )
            asset_url = bootstrap.json()["assets"][0]["url"]
            self.assertTrue(asset_url.startswith("https://cloud.example.test/api/v1/delivery/assets/"))
            delivery = self.client.get(urlparse(asset_url).path)
            self.assertEqual(delivery.status_code, 200, delivery.text)
            self.assertEqual(delivery.content, asset_bytes)
            self.assertEqual(delivery.headers["x-asset-sha256"], digest)
            self.assertEqual(delivery.headers["content-type"], "model/gltf-binary")
            self.assertEqual(delivery.headers["x-content-type-options"], "nosniff")
            self.assertEqual(delivery.headers["cache-control"], "private, no-store")

            replay = self.client.get(f"/api/v1/preview/{ticket}")
            self.assertEqual(replay.status_code, 404)

        gateway_revoked = self.client.post(
            f"/api/v1/gateways/{gateway['id']}/revoke",
            headers=owner_headers,
        )
        self.assertEqual(gateway_revoked.status_code, 200, gateway_revoked.text)
        gateway_denied = self.client.post(
            "/api/v1/sl/region-presence",
            headers={"X-InRealm-Gateway": gateway["token"]},
            json={
                "region_name": "E2E Region",
                "region_corner": "<0, 0, 0>",
                "gateway_owner_id": "owner-e2e",
                "avatar_id": "avatar-after-revoke",
            },
        )
        self.assertEqual(gateway_denied.status_code, 401)

        # Revocation also invalidates the already-issued asset bearer URL.
        revoked_delivery = self.client.get(urlparse(asset_url).path)
        self.assertEqual(revoked_delivery.status_code, 404)

        credential_id = issued.json()["credential_id"]
        with patch("backend.app.routers.owners.PROVISIONING_KEY", provisioning_key):
            revoked = self.client.post(
                f"/api/v1/admin/owners/{credential_id}/revoke",
                headers={"X-InRealm-Provisioning-Key": provisioning_key},
            )
        self.assertEqual(revoked.status_code, 200, revoked.text)
        denied = self.client.get("/api/v1/scenes", headers=owner_headers)
        self.assertEqual(denied.status_code, 401)


if __name__ == "__main__":
    unittest.main()
