"""Owner authentication must not accept any shared/hardcoded development key."""
from __future__ import annotations

import pathlib
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app.database import Base, get_db
from backend.app.main import app

ROOT = pathlib.Path(__file__).resolve().parents[1]
CONFIG_SRC = (ROOT / "backend" / "app" / "config.py").read_text(encoding="utf-8")
SECURITY_SRC = (ROOT / "backend" / "app" / "security.py").read_text(encoding="utf-8")


class OwnerAuthHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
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

    def tearDown(self) -> None:
        app.dependency_overrides.clear()
        self.engine.dispose()

    def test_no_hardcoded_or_env_shared_owner_key_in_source(self) -> None:
        self.assertNotIn("dev-owner-key", CONFIG_SRC)
        self.assertNotIn("dev-owner-key", SECURITY_SRC)
        self.assertNotIn("change-me", CONFIG_SRC)
        self.assertNotIn("OWNER_API_KEY", CONFIG_SRC)
        self.assertNotIn("OWNER_API_KEY", SECURITY_SRC)
        self.assertNotIn('return "local-owner"', SECURITY_SRC)

    def test_legacy_shared_keys_are_rejected(self) -> None:
        with patch("backend.app.routers.owners.PROVISIONING_KEY", "p" * 40):
            pass
        for key in ("dev-owner-key-change-me", "local-dev-key", "local-owner", "key-a", ""):
            headers = {"X-API-Key": key} if key else {}
            resp = self.client.post("/api/v1/scenes", headers=headers, json={"title": "Nope"})
            self.assertEqual(resp.status_code, 401, f"key={key!r} -> {resp.status_code} {resp.text}")
            self.assertIn("owner credentials", resp.json()["detail"].lower())
        # Bearer tokens go through the same per-owner credential lookup.
        for tok in ("dev-owner-key-change-me", "local-dev-key", "garbage"):
            resp = self.client.post("/api/v1/scenes", headers={"Authorization": f"Bearer {tok}"}, json={"title": "Nope"})
            self.assertEqual(resp.status_code, 401, f"bearer={tok!r} -> {resp.status_code}")

    def test_provisioned_owner_credential_works_and_revoke_is_enforced(self) -> None:
        provisioning_key = "test-provisioning-key-" + "o" * 32
        with patch("backend.app.routers.owners.PROVISIONING_KEY", provisioning_key):
            issued = self.client.post(
                "/api/v1/admin/owners",
                headers={"X-InRealm-Provisioning-Key": provisioning_key},
                json={"owner_id": "owner-hardening", "label": "hardening"},
            )
        self.assertEqual(issued.status_code, 201, issued.text)
        body = issued.json()
        headers = {"X-API-Key": body["api_key"]}
        created = self.client.post("/api/v1/scenes", headers=headers, json={"title": "Real Owner Scene"})
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(created.json()["owner_id"], "owner-hardening")

        with patch("backend.app.routers.owners.PROVISIONING_KEY", provisioning_key):
            revoked = self.client.post(
                f"/api/v1/admin/owners/{body['credential_id']}/revoke",
                headers={"X-InRealm-Provisioning-Key": provisioning_key},
            )
        self.assertEqual(revoked.status_code, 200, revoked.text)
        rejected = self.client.post("/api/v1/scenes", headers=headers, json={"title": "After Revoke"})
        self.assertEqual(rejected.status_code, 401, rejected.text)

    def test_provisioning_requires_key_not_owner_key(self) -> None:
        resp = self.client.post(
            "/api/v1/admin/owners",
            headers={"X-InRealm-Provisioning-Key": "dev-owner-key-change-me"},
            json={"owner_id": "attacker", "label": "x"},
        )
        self.assertIn(resp.status_code, (401, 503), resp.text)


if __name__ == "__main__":
    unittest.main()
