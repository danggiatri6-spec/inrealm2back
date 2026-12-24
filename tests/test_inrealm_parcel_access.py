"""Tests for default-deny parcel build access control."""
from __future__ import annotations

import json
import unittest
from unittest.mock import Mock

from fastapi import HTTPException

from backend.app.models import InRealmParcelAccess
from backend.app.routers import inrealm as inrealm_router
from backend.app.routers.inrealm import _require_parcel_build_access
from backend.app.security import SLIdentity


OWNER = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
BUILDER = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
STRANGER = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
PARCEL = "0524ce55-3a9f-4c45-b506-a66166d799f8"


class TestParcelBuildAccess(unittest.TestCase):
    def _db(self, access):
        db = Mock()
        query = Mock()
        query.filter.return_value = query
        query.one_or_none.return_value = access
        db.query.return_value = query
        return db

    def _access(self, enabled=True):
        return InRealmParcelAccess(
            parcel_uuid=PARCEL,
            manager_owner_id="owner-console-1",
            parcel_owner_avatar_uuid=OWNER,
            builder_avatar_uuids_json=json.dumps([BUILDER]),
            enabled=enabled,
        )

    def test_missing_acl_denies_by_default(self):
        with self.assertRaises(HTTPException) as caught:
            _require_parcel_build_access(self._db(None), PARCEL, SLIdentity(STRANGER, "stranger"))
        self.assertEqual(caught.exception.status_code, 403)

    def test_parcel_owner_can_build(self):
        result = _require_parcel_build_access(self._db(self._access()), PARCEL, SLIdentity(OWNER, "owner"))
        self.assertEqual(result.parcel_owner_avatar_uuid, OWNER)

    def test_explicit_builder_can_build(self):
        _require_parcel_build_access(self._db(self._access()), PARCEL, SLIdentity(BUILDER, "builder"))

    def test_unlisted_avatar_is_denied(self):
        with self.assertRaises(HTTPException) as caught:
            _require_parcel_build_access(self._db(self._access()), PARCEL, SLIdentity(STRANGER, "stranger"))
        self.assertEqual(caught.exception.status_code, 403)

    def test_disabled_acl_denies_even_owner(self):
        with self.assertRaises(HTTPException) as caught:
            _require_parcel_build_access(self._db(self._access(enabled=False)), PARCEL, SLIdentity(OWNER, "owner"))
        self.assertEqual(caught.exception.status_code, 403)



    def test_non_builder_can_read_scene_but_gets_can_build_false(self):
        calls = {}

        class FakeQuery:
            def __init__(self, model):
                self.model = model
            def filter(self, *args, **kwargs):
                return self
            def one_or_none(self):
                return self._access_row
            def order_by(self, *args, **kwargs):
                return self
            def all(self):
                return []

        access_row = self._access(enabled=True)
        inst_query = FakeQuery("inst")
        inst_query._access_row = None
        acl_query = FakeQuery("acl")
        acl_query._access_row = access_row

        db = Mock()
        db.query.side_effect = lambda model: acl_query if model is InRealmParcelAccess else inst_query

        result = inrealm_router.list_parcel_instances(PARCEL, identity=SLIdentity(STRANGER, "stranger"), db=db)
        self.assertFalse(result["canBuild"])
        self.assertEqual(result["instances"], [])
        perm = inrealm_router.get_parcel_build_permission(PARCEL, identity=SLIdentity(STRANGER, "stranger"), db=db)
        self.assertFalse(perm["canBuild"])

        for avatar in (OWNER, BUILDER):
            self.assertTrue(inrealm_router.get_parcel_build_permission(PARCEL, identity=SLIdentity(avatar, "u"), db=db)["canBuild"])

        acl_query._access_row = self._access(enabled=False)
        disabled = inrealm_router.get_parcel_build_permission(PARCEL, identity=SLIdentity(OWNER, "owner"), db=db)
        self.assertFalse(disabled["canBuild"])
        self.assertTrue(disabled["managed"])

        # Configured parcels (even denying strangers) are managed; unprovisioned
        # parcels report managed=False so the Viewer leaves native SL building alone.
        acl_query._access_row = self._access()
        stranger_perm = inrealm_router.get_parcel_build_permission(PARCEL, identity=SLIdentity(STRANGER, "stranger"), db=db)
        self.assertFalse(stranger_perm["canBuild"])
        self.assertTrue(stranger_perm["managed"])
        acl_query._access_row = None
        unprovisioned = inrealm_router.get_parcel_build_permission(PARCEL, identity=SLIdentity(OWNER, "owner"), db=db)
        self.assertFalse(unprovisioned["canBuild"])
        self.assertFalse(unprovisioned["managed"])


if __name__ == "__main__":
    unittest.main()
