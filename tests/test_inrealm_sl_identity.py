"""Tests for server-issued viewer session authentication (no shared HMAC secret)."""
from __future__ import annotations

import inspect
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app import security
from backend.app.database import Base, get_db
from backend.app.main import app
from backend.app.models import InRealmParcelAccess, RegionOwnerGrant, ViewerSession
from backend.app.routers import owners
from backend.app.security import hash_token, require_sl_avatar

AVATAR_A = "0524ce55-3a9f-4c45-b506-a66166d799f8"
AVATAR_B = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
PROVISIONING_KEY = "p" * 48


class TestViewerSessionIdentity(unittest.TestCase):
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
        self._patch = patch.object(owners, "PROVISIONING_KEY", PROVISIONING_KEY)
        self._patch.start()

    def tearDown(self) -> None:
        self._patch.stop()
        self.client.__exit__(None, None, None)
        app.dependency_overrides.clear()
        self.engine.dispose()

    def _mint(self, avatar_uuid: str = AVATAR_A, username: str = "alice.resident", **extra) -> dict:
        body = {"avatar_uuid": avatar_uuid, "username": username, "label": "test", **extra}
        response = self.client.post(
            "/api/v1/admin/viewer-sessions",
            json=body,
            headers={"X-InRealm-Provisioning-Key": PROVISIONING_KEY},
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    # ---- provisioning -------------------------------------------------------
    def test_provisioning_requires_privileged_key(self) -> None:
        body = {"avatar_uuid": AVATAR_A, "username": "alice.resident"}
        self.assertEqual(self.client.post("/api/v1/admin/viewer-sessions", json=body).status_code, 401)
        wrong = self.client.post(
            "/api/v1/admin/viewer-sessions",
            json=body,
            headers={"X-InRealm-Provisioning-Key": "wrong"},
        )
        self.assertEqual(wrong.status_code, 401)
        listing = self.client.get("/api/v1/admin/viewer-sessions")
        self.assertEqual(listing.status_code, 401)

    def test_provisioning_disabled_without_key(self) -> None:
        with patch.object(owners, "PROVISIONING_KEY", None):
            response = self.client.post(
                "/api/v1/admin/viewer-sessions",
                json={"avatar_uuid": AVATAR_A, "username": "alice.resident"},
                headers={"X-InRealm-Provisioning-Key": PROVISIONING_KEY},
            )
        self.assertEqual(response.status_code, 503)

    def test_minted_session_stores_only_hash_and_normalizes_identity(self) -> None:
        created = self._mint(
            avatar_uuid=AVATAR_A.upper(),
            username="Alice.Resident",
            attestation_ref="operator-ticket-42",
        )
        token = created["session_token"]
        self.assertTrue(token.startswith("ivs_"))
        self.assertEqual(created["avatar_uuid"], AVATAR_A)
        self.assertEqual(created["username"], "alice.resident")
        self.assertEqual(created["attestation_ref"], "operator-ticket-42")
        self.assertNotIn("token_hash", created)
        with self.Session() as db:
            row = db.query(ViewerSession).filter(ViewerSession.id == created["session_id"]).one()
            self.assertEqual(row.token_hash, hash_token(token))
            self.assertNotEqual(row.token_hash, token)
            self.assertFalse(row.revoked)

    def test_provisioning_validates_inputs_and_ttl(self) -> None:
        headers = {"X-InRealm-Provisioning-Key": PROVISIONING_KEY}
        bad_uuid = self.client.post(
            "/api/v1/admin/viewer-sessions",
            json={"avatar_uuid": "not-a-uuid", "username": "alice.resident"},
            headers=headers,
        )
        # Field length / format validation rejects non-UUID input.
        self.assertEqual(bad_uuid.status_code, 422)
        bad_user = self.client.post(
            "/api/v1/admin/viewer-sessions",
            json={"avatar_uuid": AVATAR_A, "username": "Alice Resident"},
            headers=headers,
        )
        self.assertEqual(bad_user.status_code, 422)
        for ttl in (10, 90 * 24 * 3600 + 1):
            response = self.client.post(
                "/api/v1/admin/viewer-sessions",
                json={"avatar_uuid": AVATAR_A, "username": "alice.resident", "ttl_seconds": ttl},
                headers=headers,
            )
            self.assertEqual(response.status_code, 422)

    # ---- request authentication --------------------------------------------
    def test_identity_comes_only_from_session_token(self) -> None:
        created = self._mint()
        token = created["session_token"]
        with self.Session() as db:
            identity = require_sl_avatar(authorization=f"Bearer {token}", db=db)
        self.assertEqual(identity.avatar_uuid, AVATAR_A)
        self.assertEqual(identity.username, "alice.resident")
        self.assertEqual(identity.session_id, created["session_id"])
        with self.Session() as db:
            identity = require_sl_avatar(x_viewer_session=token, db=db)
        self.assertEqual(identity.avatar_uuid, AVATAR_A)
        self.assertEqual(identity.session_id, created["session_id"])

    def test_spoofed_identity_headers_are_ignored(self) -> None:
        created = self._mint(avatar_uuid=AVATAR_A)
        response = self.client.get(
            "/api/v1/inrealm/inventory",
            headers={
                "Authorization": f"Bearer {created['session_token']}",
                "X-InRealm-SL-Avatar-UUID": AVATAR_B,
                "X-InRealm-SL-Username": "mallory.resident",
                "X-InRealm-SL-Signature": "0" * 64,
                "X-InRealm-SL-Timestamp": "9999999999",
                "X-InRealm-SL-Nonce": "replaynonce123456",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"items": []})

    def test_region_owner_grant_is_provisioned_only_by_platform_key_and_revocable(self) -> None:
        headers = {"X-InRealm-Provisioning-Key": PROVISIONING_KEY}
        body = {
            "avatar_uuid": AVATAR_B.upper(),
            "region_name": "Welcome Region",
            "region_corner": "<0, 0, 0>",
        }
        denied = self.client.post("/api/v1/admin/owners/region-owner-grants", json=body)
        self.assertEqual(denied.status_code, 401)
        created = self.client.post(
            "/api/v1/admin/owners/region-owner-grants",
            json=body,
            headers=headers,
        )
        self.assertEqual(created.status_code, 201, created.text)
        result = created.json()
        self.assertEqual(result["avatarUuid"], AVATAR_B)
        self.assertTrue(result["enabled"])
        with self.Session() as db:
            grant = db.query(RegionOwnerGrant).filter(RegionOwnerGrant.id == result["grantId"]).one()
            self.assertEqual(grant.region_name, "Welcome Region")
            self.assertEqual(grant.region_corner, "<0, 0, 0>")
        revoked = self.client.delete(
            f"/api/v1/admin/owners/region-owner-grants/{result['grantId']}",
            headers=headers,
        )
        self.assertEqual(revoked.status_code, 200, revoked.text)
        with self.Session() as db:
            grant = db.query(RegionOwnerGrant).filter(RegionOwnerGrant.id == result["grantId"]).one()
            self.assertFalse(grant.enabled)
            self.assertIsNotNone(grant.revoked_at)

    def test_parcel_build_permission_endpoint_uses_session_identity(self) -> None:
        created = self._mint(avatar_uuid=AVATAR_A)
        token = created["session_token"]
        parcel_uuid = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        with self.Session() as db:
            db.add(InRealmParcelAccess(
                parcel_uuid=parcel_uuid,
                manager_owner_id="owner-console-test",
                parcel_owner_avatar_uuid=AVATAR_A,
                builder_avatar_uuids_json="[]",
                enabled=True,
            ))
            db.commit()

        response = self.client.get(
            f"/api/v1/inrealm/parcels/{parcel_uuid}/build-permission?region_name=Test%20Region&region_corner=%3C0%2C%200%2C%200%3E",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {
            "parcelUuid": parcel_uuid,
            "managed": True,
            "canBuild": True,
        })

    def test_self_asserted_uuid_without_session_is_rejected(self) -> None:
        response = self.client.get(
            "/api/v1/inrealm/inventory",
            headers={
                "X-InRealm-SL-Avatar-UUID": AVATAR_A,
                "X-InRealm-SL-Username": "alice.resident",
            },
        )
        self.assertEqual(response.status_code, 401)
        build = self.client.get(f"/api/v1/inrealm/parcels/{AVATAR_A}/build-permission?region_name=Test%20Region&region_corner=%3C0%2C%200%2C%200%3E")
        self.assertEqual(build.status_code, 401)
        with self.assertRaises(HTTPException) as raised:
            require_sl_avatar(db=None)
        self.assertEqual(raised.exception.status_code, 401)

    def test_unknown_revoked_and_expired_sessions_are_rejected(self) -> None:
        with self.Session() as db:
            with self.assertRaises(HTTPException) as raised:
                require_sl_avatar(authorization="Bearer ivs_does_not_exist", db=db)
            self.assertEqual(raised.exception.status_code, 401)

        created = self._mint()
        token = created["session_token"]
        with self.Session() as db:
            row = db.query(ViewerSession).filter(ViewerSession.id == created["session_id"]).one()
            row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            db.commit()
            with self.assertRaises(HTTPException) as raised:
                require_sl_avatar(authorization=f"Bearer {token}", db=db)
            self.assertEqual(raised.exception.status_code, 401)
            self.assertIn("expired", raised.exception.detail.lower())

        created = self._mint()
        token = created["session_token"]
        revoked = self.client.post(
            f"/api/v1/admin/viewer-sessions/{created['session_id']}/revoke",
            headers={"X-InRealm-Provisioning-Key": PROVISIONING_KEY},
        )
        self.assertEqual(revoked.status_code, 200)
        self.assertTrue(revoked.json()["revoked"])
        denied = self.client.get("/api/v1/inrealm/inventory", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(denied.status_code, 401)

    # ---- introspection / sign-out ------------------------------------------
    def test_viewer_session_introspection_and_sign_out(self) -> None:
        created = self._mint()
        token = created["session_token"]
        me = self.client.get("/api/v1/viewer/session", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(me.status_code, 200, me.text)
        payload = me.json()
        self.assertEqual(payload["avatar_uuid"], AVATAR_A)
        self.assertEqual(payload["username"], "alice.resident")
        self.assertNotIn("session_token", payload)
        self.assertEqual(self.client.get("/api/v1/viewer/session").status_code, 401)

        out = self.client.post("/api/v1/viewer/session/sign-out", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(out.status_code, 200)
        self.assertTrue(out.json()["revoked"])
        again = self.client.get("/api/v1/viewer/session", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(again.status_code, 401)

    def test_admin_list_shows_sessions_without_raw_tokens(self) -> None:
        created = self._mint()
        listing = self.client.get(
            f"/api/v1/admin/viewer-sessions?avatar_uuid={AVATAR_A}",
            headers={"X-InRealm-Provisioning-Key": PROVISIONING_KEY},
        )
        self.assertEqual(listing.status_code, 200)
        rows = listing.json()["sessions"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["session_id"], created["session_id"])
        self.assertNotIn("session_token", rows[0])
        self.assertNotIn(created["session_token"], listing.text)

    # ---- removed shared-secret design --------------------------------------
    def test_shared_viewer_hmac_secret_is_gone(self) -> None:
        self.assertFalse(hasattr(security, "INREALM_VIEWER_SECRET"))
        source = inspect.getsource(security)
        self.assertNotIn("INREALM_VIEWER_SECRET", source)
        self.assertNotIn("X-InRealm-SL-Avatar-UUID", source)
        params = set(inspect.signature(require_sl_avatar).parameters)
        self.assertEqual(params, {"authorization", "x_viewer_session", "db"})


if __name__ == "__main__":
    unittest.main()
