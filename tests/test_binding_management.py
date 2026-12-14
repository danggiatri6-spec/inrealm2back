from __future__ import annotations

import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app.database import Base, get_db
from backend.app.main import app


class BindingManagementApiTests(unittest.TestCase):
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
        self.provisioning_key = "binding-test-provisioning-" + "x" * 32
        self.headers_by_owner: dict[str, dict[str, str]] = {}
        with patch("backend.app.routers.owners.PROVISIONING_KEY", self.provisioning_key):
            for owner_id in ("binding-owner-a", "binding-owner-b"):
                issued = self.client.post(
                    "/api/v1/admin/owners",
                    headers={"X-InRealm-Provisioning-Key": self.provisioning_key},
                    json={"owner_id": owner_id, "label": "binding tests"},
                )
                self.assertEqual(issued.status_code, 201, issued.text)
                self.headers_by_owner[owner_id] = {
                    "X-API-Key": issued.json()["api_key"]
                }

        self.owner_headers = self.headers_by_owner["binding-owner-a"]
        scene = self.client.post(
            "/api/v1/scenes",
            headers=self.owner_headers,
            json={"title": "Binding target"},
        )
        self.assertEqual(scene.status_code, 201, scene.text)
        gateway = self.client.post(
            "/api/v1/gateways",
            headers=self.owner_headers,
            json={"label": "Binding gateway"},
        )
        self.assertEqual(gateway.status_code, 201, gateway.text)
        self.gateway_id = gateway.json()["id"]
        created = self.client.post(
            "/api/v1/bindings",
            headers=self.owner_headers,
            json={
                "gateway_id": self.gateway_id,
                "scene_id": scene.json()["id"],
                "region_name": "Test Region",
                "region_corner": "<0, 0, 0>",
            },
        )
        self.assertEqual(created.status_code, 201, created.text)
        self.binding_id = created.json()["id"]

    def tearDown(self) -> None:
        self.client.__exit__(None, None, None)
        app.dependency_overrides.clear()
        self.engine.dispose()

    def test_owner_can_disable_and_reenable_binding(self) -> None:
        disabled = self.client.patch(
            f"/api/v1/bindings/{self.binding_id}",
            headers=self.owner_headers,
            json={"enabled": False},
        )
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertFalse(disabled.json()["enabled"])

        listed = self.client.get("/api/v1/bindings", headers=self.owner_headers)
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertFalse(listed.json()[0]["enabled"])

        enabled = self.client.patch(
            f"/api/v1/bindings/{self.binding_id}",
            headers=self.owner_headers,
            json={"enabled": True},
        )
        self.assertEqual(enabled.status_code, 200, enabled.text)
        self.assertTrue(enabled.json()["enabled"])

    def test_binding_management_is_tenant_scoped(self) -> None:
        foreign_headers = self.headers_by_owner["binding-owner-b"]
        update = self.client.patch(
            f"/api/v1/bindings/{self.binding_id}",
            headers=foreign_headers,
            json={"enabled": False},
        )
        self.assertEqual(update.status_code, 404)

        delete = self.client.delete(
            f"/api/v1/bindings/{self.binding_id}",
            headers=foreign_headers,
        )
        self.assertEqual(delete.status_code, 404)

        still_present = self.client.get("/api/v1/bindings", headers=self.owner_headers)
        self.assertEqual(still_present.status_code, 200)
        self.assertEqual(len(still_present.json()), 1)

    def test_owner_can_delete_binding_and_missing_binding_is_404(self) -> None:
        deleted = self.client.delete(
            f"/api/v1/bindings/{self.binding_id}",
            headers=self.owner_headers,
        )
        self.assertEqual(deleted.status_code, 204)

        listed = self.client.get("/api/v1/bindings", headers=self.owner_headers)
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.json(), [])

        missing = self.client.patch(
            f"/api/v1/bindings/{self.binding_id}",
            headers=self.owner_headers,
            json={"enabled": False},
        )
        self.assertEqual(missing.status_code, 404)


if __name__ == "__main__":
    unittest.main()
