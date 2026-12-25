"""Visibility enforcement for avatar-facing scene catalog."""
from __future__ import annotations

import unittest
from unittest.mock import patch
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from fastapi.testclient import TestClient

from backend.app.database import Base, get_db
from backend.app.main import app
from backend.app.models import InRealmSceneAllowedAvatar, Scene, SceneAvatarGrant
from backend.app.routers import owners

AVATAR = "0524ce55-3a9f-4c45-b506-a66166d799f8"
PROVISIONING_KEY = "p" * 48


class TestAvatarSceneCatalogVisibility(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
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
        self.patch = patch.object(owners, "PROVISIONING_KEY", PROVISIONING_KEY)
        self.patch.start()
        created = self.client.post(
            "/api/v1/admin/viewer-sessions",
            json={"avatar_uuid": AVATAR, "username": "catalog-user"},
            headers={"X-InRealm-Provisioning-Key": PROVISIONING_KEY},
        )
        self.assertEqual(created.status_code, 201, created.text)
        self.token = created.json()["session_token"]
        with self.Session() as db:
            db.add(InRealmSceneAllowedAvatar(avatar_name="catalog-user"))
            db.add_all([
                Scene(id="public-scene", owner_id="owner-a", title="Public", status="published", visibility="public"),
                Scene(id="private-scene", owner_id="owner-b", title="Private", status="published", visibility="private"),
                Scene(id="draft-scene", owner_id="owner-c", title="Draft", status="draft", visibility="public"),
                Scene(id="unlisted-scene", owner_id="owner-d", title="Unlisted", status="published", visibility="unlisted"),
            ])
            db.commit()

    def tearDown(self):
        self.patch.stop()
        self.client.__exit__(None, None, None)
        app.dependency_overrides.clear()
        self.engine.dispose()

    def test_private_and_unlisted_rez_require_scene_specific_grants(self):
        headers = {"Authorization": f"Bearer {self.token}"}
        payload = {"region_name": "Test Region", "parcel_uuid": ""}

        for scene_id in ("private-scene", "unlisted-scene"):
            denied = self.client.post(
                f"/api/v1/inrealm/scenes/{scene_id}/rez",
                json=payload,
                headers=headers,
            )
            self.assertEqual(denied.status_code, 403, denied.text)

        with self.Session() as db:
            db.add_all([
                SceneAvatarGrant(
                    id="grant-private",
                    scene_id="private-scene",
                    avatar_uuid=AVATAR,
                    granted_by_owner_id="owner-b",
                ),
                SceneAvatarGrant(
                    id="grant-unlisted",
                    scene_id="unlisted-scene",
                    avatar_uuid=AVATAR,
                    granted_by_owner_id="owner-d",
                ),
            ])
            db.commit()

        for scene_id in ("private-scene", "unlisted-scene"):
            allowed = self.client.post(
                f"/api/v1/inrealm/scenes/{scene_id}/rez",
                json=payload,
                headers=headers,
            )
            self.assertEqual(allowed.status_code, 200, allowed.text)

        with self.Session() as db:
            grant = db.query(SceneAvatarGrant).filter_by(scene_id="unlisted-scene").one()
            grant.enabled = False
            db.commit()
        revoked = self.client.post(
            "/api/v1/inrealm/scenes/unlisted-scene/rez",
            json=payload,
            headers=headers,
        )
        self.assertEqual(revoked.status_code, 403, revoked.text)

    def test_avatar_catalog_only_lists_published_public_scenes(self):
        response = self.client.get("/api/v1/inrealm/scenes", headers={"Authorization": f"Bearer {self.token}"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([row["scene_id"] for row in response.json()["scenes"]], ["public-scene"])


if __name__ == "__main__":
    unittest.main()
