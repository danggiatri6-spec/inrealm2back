from __future__ import annotations

import base64
import hashlib
import hmac
import json
import struct
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app.database import Base, get_db
from backend.app.main import app
from backend.app.models import Scene, SceneRevision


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


def signed_bridge_token(secret: str, *, jti: str, source_scene_id: str = "space-123", source_owner_id: str = "imago-user-123", role: str = "creator", scope: list[str] | None = None) -> str:
    now = int(time.time())
    claims = {
        "iss": "imago",
        "aud": "inrealm-scene-bridge",
        "sub": "imago-user-123",
        "role": role,
        "scope": scope or ["scene:write"],
        "iat": now,
        "exp": now + 90,
        "jti": jti,
        "source_scene_id": source_scene_id,
        "source_owner_id": source_owner_id,
    }
    encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    signature = hmac.new(secret.encode(), encoded.encode("ascii"), hashlib.sha256).digest()
    return encoded + "." + base64.urlsafe_b64encode(signature).rstrip(b"=").decode()


class ImagoSceneBridgeTests(unittest.TestCase):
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
        self.secret = "test-imago-bridge-secret-" + "x" * 32

    def tearDown(self) -> None:
        self.client.__exit__(None, None, None)
        app.dependency_overrides.clear()
        self.engine.dispose()

    def test_creator_can_save_scene_and_update_same_scene_revision(self) -> None:
        manifest = {
            "skyColor": "#78a9d2",
            "fogColor": "#c5d6e6",
            "ambientIntensity": 0.8,
            "water": {"mode": "ocean", "levelY": 2, "waveHeight": 0.2},
            "primitives": [{"id": "tree-1", "type": "tree", "position": [0, 0, 0]}],
        }
        metadata = {
            "sourceSceneId": "space-123",
            "sourceRevision": "rev-8",
            "title": "Imago Island",
            "description": "Imported from Imago",
            "visibility": "private",
            "sceneManifest": manifest,
        }
        glb = minimal_glb()
        stored: dict[str, bytes] = {}

        with patch("backend.app.routers.imago_bridge.IMAGO_BRIDGE_SECRET", self.secret), patch(
            "backend.app.storage.put_bytes",
            side_effect=lambda data: stored.setdefault(hashlib.sha256(data).hexdigest(), data)
            and hashlib.sha256(data).hexdigest(),
        ):
            token = signed_bridge_token(self.secret, jti="one-use-token-1")
            response = self.client.post(
                "/api/v1/integrations/imago/scenes",
                headers={"Authorization": f"Bearer {token}"},
                data={"metadata_json": json.dumps(metadata)},
                files={"file": ("imago-island.glb", glb, "model/gltf-binary")},
            )
            self.assertEqual(response.status_code, 201, response.text)
            first = response.json()
            self.assertEqual(first["revisionNumber"], 1)
            self.assertEqual(first["status"], "draft")
            self.assertTrue(first["created"])

            with self.Session() as db:
                scene = db.query(Scene).filter(Scene.id == first["sceneId"]).one()
                revision = db.query(SceneRevision).filter_by(scene_id=scene.id, revision_number=1).one()
                saved_manifest = json.loads(revision.manifest_json)
                self.assertEqual(scene.owner_id, "imago:imago-user-123")
                self.assertEqual(saved_manifest["imago"]["sourceManifest"], manifest)
                self.assertEqual(saved_manifest["objects"]["optionalGlb"], "objects/scene.glb")

            replay = self.client.post(
                "/api/v1/integrations/imago/scenes",
                headers={"Authorization": f"Bearer {token}"},
                data={"metadata_json": json.dumps(metadata)},
                files={"file": ("imago-island.glb", glb, "model/gltf-binary")},
            )
            self.assertEqual(replay.status_code, 401, replay.text)

            next_token = signed_bridge_token(self.secret, jti="one-use-token-2")
            second = self.client.post(
                "/api/v1/integrations/imago/scenes",
                headers={"Authorization": f"Bearer {next_token}"},
                data={"metadata_json": json.dumps(metadata)},
                files={"file": ("imago-island.glb", glb, "model/gltf-binary")},
            )
            self.assertEqual(second.status_code, 201, second.text)
            self.assertFalse(second.json()["created"])
            self.assertEqual(second.json()["sceneId"], first["sceneId"])
            self.assertEqual(second.json()["revisionNumber"], 2)

    def test_creator_scene_list_is_scoped_to_its_imago_owner(self) -> None:
        with self.Session() as db:
            db.add_all([
                Scene(
                    id="scene-imago-own",
                    owner_id="imago:imago-user-123",
                    title="Own Imago Scene",
                    description="",
                    visibility="private",
                    status="draft",
                    current_revision=1,
                ),
                Scene(
                    id="scene-imago-other",
                    owner_id="imago:other-user",
                    title="Other Imago Scene",
                    description="",
                    visibility="public",
                    status="published",
                    current_revision=2,
                ),
                Scene(
                    id="scene-native",
                    owner_id="native-owner",
                    title="Native Scene",
                    description="",
                    visibility="public",
                    status="published",
                    current_revision=1,
                ),
            ])
            db.commit()

        token = signed_bridge_token(
            self.secret,
            jti="list-own-scenes",
            source_scene_id="*",
            source_owner_id="imago-user-123",
            scope=["scene:read"],
        )
        with patch("backend.app.routers.imago_bridge.IMAGO_BRIDGE_SECRET", self.secret):
            response = self.client.get(
                "/api/v1/integrations/imago/scenes",
                headers={"Authorization": f"Bearer {token}"},
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["count"], 1)
        self.assertEqual(response.json()["scenes"][0]["id"], "scene-imago-own")

    def test_admin_scene_list_can_read_all_imago_owned_scenes(self) -> None:
        with self.Session() as db:
            db.add_all([
                Scene(
                    id="scene-admin-one",
                    owner_id="imago:user-one",
                    title="One",
                    description="",
                    visibility="private",
                    status="draft",
                    current_revision=1,
                ),
                Scene(
                    id="scene-admin-two",
                    owner_id="imago:user-two",
                    title="Two",
                    description="",
                    visibility="public",
                    status="published",
                    current_revision=1,
                ),
                Scene(
                    id="scene-admin-native",
                    owner_id="native-owner",
                    title="Native",
                    description="",
                    visibility="public",
                    status="published",
                    current_revision=1,
                ),
            ])
            db.commit()
        token = signed_bridge_token(
            self.secret,
            jti="list-admin-scenes",
            source_scene_id="*",
            source_owner_id="*",
            role="admin",
            scope=["scene:read"],
        )
        with patch("backend.app.routers.imago_bridge.IMAGO_BRIDGE_SECRET", self.secret):
            response = self.client.get(
                "/api/v1/integrations/imago/scenes",
                headers={"Authorization": f"Bearer {token}"},
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["count"], 2)
        self.assertEqual(
            {row["id"] for row in response.json()["scenes"]},
            {"scene-admin-one", "scene-admin-two"},
        )

    def test_token_cannot_export_a_different_source_scene(self) -> None:
        metadata = {
            "sourceSceneId": "space-other",
            "title": "Wrong Scene",
            "visibility": "private",
            "sceneManifest": {},
        }
        token = signed_bridge_token(self.secret, jti="scoped-token", source_scene_id="space-123")
        with patch("backend.app.routers.imago_bridge.IMAGO_BRIDGE_SECRET", self.secret):
            response = self.client.post(
                "/api/v1/integrations/imago/scenes",
                headers={"Authorization": f"Bearer {token}"},
                data={"metadata_json": json.dumps(metadata)},
                files={"file": ("scene.glb", minimal_glb(), "model/gltf-binary")},
            )
        self.assertEqual(response.status_code, 403, response.text)


if __name__ == "__main__":
    unittest.main()
