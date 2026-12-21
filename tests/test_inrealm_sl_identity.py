"""Unit tests for SL identity normalization and signed viewer authentication."""
from __future__ import annotations

import unittest
from uuid import UUID

from fastapi import HTTPException

from backend.app import security


class TestInRealmSLIdentity(unittest.TestCase):
    def setUp(self) -> None:
        self.original_secret = security.INREALM_VIEWER_SECRET
        security.INREALM_VIEWER_SECRET = None

    def tearDown(self) -> None:
        security.INREALM_VIEWER_SECRET = self.original_secret

    def test_identity_normalizes_uuid_and_username(self) -> None:
        identity = security.require_sl_avatar(
            x_avatar_uuid="0524CE55-3A9F-4C45-B506-A66166D799F8",
            x_username="Alice.Resident",
            db=None,
        )
        self.assertEqual(identity.avatar_uuid, "0524ce55-3a9f-4c45-b506-a66166d799f8")
        self.assertEqual(identity.username, "alice.resident")
        self.assertEqual(str(UUID(identity.avatar_uuid)), identity.avatar_uuid)

    def test_rejects_invalid_avatar_uuid(self) -> None:
        with self.assertRaises(HTTPException) as raised:
            security.require_sl_avatar(
                x_avatar_uuid="not-a-uuid",
                x_username="alice.resident",
                db=None,
            )
        self.assertEqual(raised.exception.status_code, 401)

    def test_rejects_invalid_username(self) -> None:
        with self.assertRaises(HTTPException) as raised:
            security.require_sl_avatar(
                x_avatar_uuid="0524ce55-3a9f-4c45-b506-a66166d799f8",
                x_username="Alice Resident",
                db=None,
            )
        self.assertEqual(raised.exception.status_code, 401)


if __name__ == "__main__":
    unittest.main()
