"""Tests for default-deny parcel build access control."""
from __future__ import annotations

import json
import inspect
import unittest
from pydantic import ValidationError
from unittest.mock import Mock

from fastapi import HTTPException

from backend.app.models import InRealmParcelAccess, RegionBinding, RegionOwnerGrant
from backend.app.routers import inrealm
from backend.app.routers.inrealm import _active_parcel_binding, _require_parcel_build_access, _require_parcel_context_build_access, _resolve_scene_region_binding, get_parcel_build_permission, region_owner_set_parcel_access
from backend.app.routers.inrealm import ParcelAccessUpdate
from backend.app.security import SLIdentity


OWNER = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
BUILDER = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
STRANGER = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
PARCEL = "0524ce55-3a9f-4c45-b506-a66166d799f8"


class TestParcelBuildAccess(unittest.TestCase):
    def _db(self, access):
        db = Mock()
        acl_query = Mock()
        acl_query.filter.return_value = acl_query
        acl_query.one_or_none.return_value = access
        binding_query = Mock()
        binding_query.filter.return_value = binding_query
        binding_query.order_by.return_value = binding_query
        binding_query.limit.return_value = binding_query
        binding_query.all.return_value = []
        region_query = Mock()
        region_query.filter.return_value = region_query
        region_query.all.return_value = []
        grant_query = Mock()
        grant_query.filter.return_value = grant_query
        grant_query.one_or_none.return_value = None
        db.query.side_effect = [acl_query, binding_query, region_query, grant_query]
        return db

    def _access(self, enabled=True):
        return InRealmParcelAccess(
            parcel_uuid=PARCEL,
            manager_owner_id="owner-console-1",
            parcel_owner_avatar_uuid=OWNER,
            builder_avatar_uuids_json=json.dumps([BUILDER]),
            enabled=enabled,
        )

    def test_malformed_builder_acl_json_fails_closed(self):
        malformed = InRealmParcelAccess(
            parcel_uuid=PARCEL,
            manager_owner_id="owner-console-1",
            parcel_owner_avatar_uuid=OWNER,
            builder_avatar_uuids_json="{not-json",
            enabled=True,
        )
        result = get_parcel_build_permission(PARCEL, SLIdentity(BUILDER, "builder"), self._db(malformed), region_name="Test Region", region_corner="<0, 0, 0>")
        self.assertTrue(result["managed"])
        self.assertFalse(result["canBuild"])
        with self.assertRaises(HTTPException) as caught:
            _require_parcel_build_access(self._db(malformed), PARCEL, SLIdentity(BUILDER, "builder"))
        self.assertEqual(caught.exception.status_code, 403)

    def test_build_permission_endpoint_reports_unmanaged_parcel(self):
        result = get_parcel_build_permission(PARCEL, SLIdentity(STRANGER, "stranger"), self._db(None), region_name="Test Region", region_corner="<0, 0, 0>")
        self.assertEqual(result, {"parcelUuid": PARCEL, "managed": False, "canBuild": False, "role": "player", "scope": "none"})

    def test_ambiguous_parcel_bindings_do_not_grant_region_owner_access(self):
        query = Mock()
        query.filter.return_value = query
        query.order_by.return_value = query
        query.limit.return_value = query
        query.all.return_value = [
            RegionBinding(id=1, gateway_id="g1", scene_id="s1", parcel_id=PARCEL, region_name="Region A", region_corner="<0,0,0>", enabled=True),
            RegionBinding(id=2, gateway_id="g2", scene_id="s2", parcel_id=PARCEL, region_name="Region B", region_corner="<256,0,0>", enabled=True),
        ]
        db = Mock()
        db.query.return_value = query
        self.assertIsNone(_active_parcel_binding(db, PARCEL))

    def test_stale_parcel_binding_region_context_denies_parcel_owner(self):
        acl_query = Mock()
        acl_query.filter.return_value = acl_query
        acl_query.one_or_none.return_value = self._access()
        parcel_bindings = Mock()
        parcel_bindings.filter.return_value = parcel_bindings
        parcel_bindings.order_by.return_value = parcel_bindings
        parcel_bindings.all.return_value = [RegionBinding(
            id=3, gateway_id="gateway-1", scene_id="scene-1", parcel_id=PARCEL,
            region_name="Old Region", region_corner="<0, 0, 0>", enabled=True,
        )]
        region_bindings = Mock()
        region_bindings.filter.return_value = region_bindings
        region_bindings.all.return_value = []
        db = Mock()
        db.query.side_effect = [acl_query, parcel_bindings, region_bindings]
        result = get_parcel_build_permission(
            PARCEL, SLIdentity(OWNER, "parcel-owner"), db,
            region_name="Current Region", region_corner="<256, 0, 0>",
        )
        self.assertTrue(result["managed"])
        self.assertFalse(result["canBuild"])

    def test_region_wide_binding_without_parcel_id_is_managed_and_denied(self):
        acl_query = Mock()
        acl_query.filter.return_value = acl_query
        acl_query.one_or_none.return_value = None
        parcel_bindings = Mock()
        parcel_bindings.filter.return_value = parcel_bindings
        parcel_bindings.order_by.return_value = parcel_bindings
        parcel_bindings.all.return_value = []
        region_bindings = Mock()
        region_bindings.filter.return_value = region_bindings
        region_bindings.all.return_value = [RegionBinding(
            id=7, gateway_id="gateway-1", scene_id="scene-region", parcel_id="",
            region_name="Test Region", region_corner="<0, 0, 0>", enabled=True,
        )]
        grant_query = Mock()
        grant_query.filter.return_value = grant_query
        grant_query.one_or_none.return_value = None
        db = Mock()
        db.query.side_effect = [acl_query, parcel_bindings, region_bindings, grant_query]
        result = get_parcel_build_permission(
            PARCEL, SLIdentity(STRANGER, "player"), db,
            region_name="Test Region", region_corner="<0, 0, 0>",
        )
        self.assertTrue(result["managed"])
        self.assertFalse(result["canBuild"])

    def test_parcel_acl_does_not_authorize_region_wide_scene_binding(self):
        acl_query = Mock()
        acl_query.filter.return_value = acl_query
        acl_query.one_or_none.return_value = self._access()
        parcel_bindings = Mock()
        parcel_bindings.filter.return_value = parcel_bindings
        parcel_bindings.order_by.return_value = parcel_bindings
        parcel_bindings.all.return_value = []
        region_bindings = Mock()
        region_bindings.filter.return_value = region_bindings
        region_bindings.all.return_value = [RegionBinding(
            id=7, gateway_id="gateway-1", scene_id="scene-region", parcel_id="",
            region_name="Test Region", region_corner="<0, 0, 0>", enabled=True,
        )]
        grant_query = Mock()
        grant_query.filter.return_value = grant_query
        grant_query.one_or_none.return_value = None
        db = Mock()
        db.query.side_effect = [acl_query, parcel_bindings, region_bindings, grant_query]
        result = get_parcel_build_permission(
            PARCEL, SLIdentity(OWNER, "parcel-owner"), db,
            region_name="Test Region", region_corner="<0, 0, 0>",
        )
        self.assertTrue(result["managed"])
        self.assertFalse(result["canBuild"])
        self.assertEqual(result["role"], "player")

    def test_region_wide_binding_allows_only_exact_region_owner_grant(self):
        acl_query = Mock()
        acl_query.filter.return_value = acl_query
        acl_query.one_or_none.return_value = None
        parcel_bindings = Mock()
        parcel_bindings.filter.return_value = parcel_bindings
        parcel_bindings.order_by.return_value = parcel_bindings
        parcel_bindings.all.return_value = []
        region_bindings = Mock()
        region_bindings.filter.return_value = region_bindings
        region_bindings.all.return_value = [RegionBinding(
            id=7, gateway_id="gateway-1", scene_id="scene-region", parcel_id="",
            region_name="Test Region", region_corner="<0, 0, 0>", enabled=True,
        )]
        grant_query = Mock()
        grant_query.filter.return_value = grant_query
        grant_query.one_or_none.return_value = RegionOwnerGrant(
            id="rog_region", avatar_uuid=STRANGER, region_name="Test Region",
            region_corner="<0, 0, 0>", granted_by_owner_id="owner-console-1", enabled=True,
        )
        db = Mock()
        db.query.side_effect = [acl_query, parcel_bindings, region_bindings, grant_query]
        result = get_parcel_build_permission(
            PARCEL, SLIdentity(STRANGER, "region-owner"), db,
            region_name="Test Region", region_corner="<0, 0, 0>",
        )
        self.assertTrue(result["managed"])
        self.assertTrue(result["canBuild"])
        self.assertEqual(result["role"], "region_owner")

    def test_ambiguous_active_bindings_remain_managed_and_denied(self):
        acl_query = Mock()
        acl_query.filter.return_value = acl_query
        acl_query.one_or_none.return_value = None
        bindings_query = Mock()
        bindings_query.filter.return_value = bindings_query
        bindings_query.order_by.return_value = bindings_query
        bindings_query.all.return_value = [
            RegionBinding(id=1, gateway_id="g1", scene_id="s1", parcel_id=PARCEL, region_name="Region A", region_corner="<0,0,0>", enabled=True),
            RegionBinding(id=2, gateway_id="g2", scene_id="s2", parcel_id=PARCEL, region_name="Region B", region_corner="<256,0,0>", enabled=True),
        ]
        db = Mock()
        region_query = Mock()
        region_query.filter.return_value = region_query
        region_query.all.return_value = []
        db.query.side_effect = [acl_query, bindings_query, region_query]
        result = get_parcel_build_permission(PARCEL, SLIdentity(STRANGER, "player"), db, region_name="Test Region", region_corner="<0, 0, 0>")
        self.assertTrue(result["managed"])
        self.assertFalse(result["canBuild"])
        self.assertEqual(result["role"], "player")

    def test_active_scene_binding_without_acl_is_managed_and_denied(self):
        db = Mock()
        acl_query = Mock()
        acl_query.filter.return_value = acl_query
        acl_query.one_or_none.return_value = None
        binding_query = Mock()
        binding_query.filter.return_value = binding_query
        binding_query.order_by.return_value = binding_query
        binding_query.limit.return_value = binding_query
        binding_query.all.return_value = [RegionBinding(
            id=1, gateway_id="gateway-1", scene_id="scene-1",
            parcel_id=PARCEL, region_name="Test Region",
            region_corner="<0, 0, 0>", enabled=True,
        )]
        grant_query = Mock()
        grant_query.filter.return_value = grant_query
        grant_query.one_or_none.return_value = None
        region_query = Mock()
        region_query.filter.return_value = region_query
        region_query.all.return_value = [RegionBinding(
            id=1, gateway_id="gateway-1", scene_id="scene-1", parcel_id=PARCEL,
            region_name="Test Region", region_corner="<0, 0, 0>", enabled=True,
        )]
        db.query.side_effect = [acl_query, binding_query, region_query, grant_query]

        result = get_parcel_build_permission(PARCEL, SLIdentity(STRANGER, "stranger"), db, region_name="Test Region", region_corner="<0, 0, 0>")
        self.assertTrue(result["managed"])
        self.assertFalse(result["canBuild"])
        self.assertEqual(result["role"], "player")
        self.assertEqual(result["scope"], "none")

    def test_region_owner_can_build_in_exact_bound_region_without_parcel_acl(self):
        db = Mock()
        access_query = Mock()
        access_query.filter.return_value = access_query
        access_query.one_or_none.return_value = None
        binding = RegionBinding(
            id=1, gateway_id="gateway-1", scene_id="scene-1",
            parcel_id=PARCEL, region_name="Test Region",
            region_corner="<0, 0, 0>", enabled=True,
        )
        binding_query = Mock()
        binding_query.filter.return_value = binding_query
        binding_query.order_by.return_value = binding_query
        binding_query.limit.return_value = binding_query
        binding_query.all.return_value = [binding]
        grant_query = Mock()
        grant_query.filter.return_value = grant_query
        grant_query.one_or_none.return_value = RegionOwnerGrant(
            id="rog_test", avatar_uuid=STRANGER, region_name="Test Region",
            region_corner="<0, 0, 0>", granted_by_owner_id="owner-console-1", enabled=True,
        )
        region_query = Mock()
        region_query.filter.return_value = region_query
        region_query.all.return_value = [binding]
        db.query.side_effect = [access_query, binding_query, region_query, grant_query]

        result = get_parcel_build_permission(PARCEL, SLIdentity(STRANGER, "region-owner"), db, region_name="Test Region", region_corner="<0, 0, 0>")
        self.assertTrue(result["managed"])
        self.assertTrue(result["canBuild"])
        self.assertEqual(result["role"], "region_owner")
        self.assertEqual(result["scope"], "region")

    def test_region_owner_grant_is_enforced_on_mutating_build_acl_helper(self):
        db = Mock()
        acl_query = Mock()
        acl_query.filter.return_value = acl_query
        acl_query.one_or_none.return_value = None
        binding_query = Mock()
        binding_query.filter.return_value = binding_query
        binding_query.order_by.return_value = binding_query
        binding_query.limit.return_value = binding_query
        binding_query.all.return_value = [RegionBinding(
            id=1, gateway_id="gateway-1", scene_id="scene-1",
            parcel_id=PARCEL, region_name="Test Region",
            region_corner="<0, 0, 0>", enabled=True,
        )]
        grant_query = Mock()
        grant_query.filter.return_value = grant_query
        grant_query.one_or_none.return_value = RegionOwnerGrant(
            id="rog_test", avatar_uuid=STRANGER, region_name="Test Region",
            region_corner="<0, 0, 0>", enabled=True,
        )
        db.query.side_effect = [acl_query, binding_query, grant_query]
        self.assertIsNone(_require_parcel_build_access(db, PARCEL, SLIdentity(STRANGER, "region-owner")))

    def test_region_owner_can_manage_parcel_acl_only_with_exact_region_grant(self):
        db = Mock()
        binding_query = Mock()
        binding_query.filter.return_value = binding_query
        binding_query.order_by.return_value = binding_query
        binding_query.limit.return_value = binding_query
        binding_query.all.return_value = [RegionBinding(
            id=1, gateway_id="gateway-1", scene_id="scene-1",
            parcel_id=PARCEL, region_name="Test Region",
            region_corner="<0, 0, 0>", enabled=True,
        )]
        grant_query = Mock()
        grant_query.filter.return_value = grant_query
        grant_query.one_or_none.return_value = RegionOwnerGrant(
            id="rog_test", avatar_uuid=STRANGER, region_name="Test Region",
            region_corner="<0, 0, 0>", enabled=True,
        )
        acl_query = Mock()
        acl_query.filter.return_value = acl_query
        acl_query.one_or_none.return_value = None
        db.query.side_effect = [binding_query, grant_query, acl_query]

        result = region_owner_set_parcel_access(
            PARCEL,
            ParcelAccessUpdate(parcel_owner_avatar_uuid=OWNER, builder_avatar_uuids=[BUILDER]),
            SLIdentity(STRANGER, "region-owner"),
            db,
        )
        self.assertEqual(result["parcelOwnerAvatarUuid"], OWNER)
        self.assertEqual(result["builderAvatarUuids"], [BUILDER])
        self.assertEqual(result["managedBy"], "region_owner")
        db.add.assert_called_once()
        db.commit.assert_called_once()

    def test_non_region_owner_cannot_manage_parcel_acl(self):
        db = Mock()
        binding_query = Mock()
        binding_query.filter.return_value = binding_query
        binding_query.order_by.return_value = binding_query
        binding_query.limit.return_value = binding_query
        binding_query.all.return_value = [RegionBinding(
            id=1, gateway_id="gateway-1", scene_id="scene-1",
            parcel_id=PARCEL, region_name="Test Region",
            region_corner="<0, 0, 0>", enabled=True,
        )]
        grant_query = Mock()
        grant_query.filter.return_value = grant_query
        grant_query.one_or_none.return_value = None
        db.query.side_effect = [binding_query, grant_query]
        with self.assertRaises(HTTPException) as caught:
            region_owner_set_parcel_access(
                PARCEL,
                ParcelAccessUpdate(parcel_owner_avatar_uuid=OWNER),
                SLIdentity(STRANGER, "player"),
                db,
            )
        self.assertEqual(caught.exception.status_code, 403)
        db.commit.assert_not_called()

    def test_region_owner_grant_does_not_apply_to_other_region_corner(self):
        db = Mock()
        access_query = Mock()
        access_query.filter.return_value = access_query
        access_query.one_or_none.return_value = None
        binding_query = Mock()
        binding_query.filter.return_value = binding_query
        binding_query.order_by.return_value = binding_query
        binding_query.limit.return_value = binding_query
        binding_query.all.return_value = [RegionBinding(
            id=1, gateway_id="gateway-1", scene_id="scene-1",
            parcel_id=PARCEL, region_name="Test Region",
            region_corner="<256, 0, 0>", enabled=True,
        )]
        region_query = Mock()
        region_query.filter.return_value = region_query
        region_query.all.return_value = [RegionBinding(
            id=1, gateway_id="gateway-1", scene_id="scene-1", parcel_id=PARCEL,
            region_name="Test Region", region_corner="<256, 0, 0>", enabled=True,
        )]
        db.query.side_effect = [access_query, binding_query, region_query]

        result = get_parcel_build_permission(
            PARCEL, SLIdentity(STRANGER, "player"), db,
            region_name="Test Region", region_corner="<0, 0, 0>",
        )
        self.assertFalse(result["canBuild"])
        self.assertEqual(result["role"], "player")

    def test_scene_binding_resolution_requires_exact_region_corner_when_ambiguous(self):
        query = Mock()
        query.filter.return_value = query
        query.order_by.return_value = query
        query.all.return_value = [
            RegionBinding(id=1, gateway_id="g1", scene_id="scene-1", parcel_id=PARCEL, region_name="Test Region", region_corner="<0, 0, 0>", enabled=True),
            RegionBinding(id=2, gateway_id="g1", scene_id="scene-1", parcel_id=PARCEL, region_name="Test Region", region_corner="<256, 0, 0>", enabled=True),
        ]
        db = Mock()
        db.query.return_value = query
        self.assertEqual(_resolve_scene_region_binding(db, "scene-1", "Test Region", "<256,0,0>", PARCEL).id, 2)
        self.assertIsNone(_resolve_scene_region_binding(db, "scene-1", "Test Region", "", PARCEL))

    def test_scene_binding_resolution_requires_exact_parcel_when_scene_is_deployed_twice(self):
        other_parcel = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
        query = Mock()
        query.filter.return_value = query
        query.order_by.return_value = query
        query.all.return_value = [
            RegionBinding(id=1, gateway_id="g1", scene_id="scene-1", parcel_id=PARCEL, region_name="Test Region", region_corner="<0, 0, 0>", enabled=True),
            RegionBinding(id=2, gateway_id="g1", scene_id="scene-1", parcel_id=other_parcel, region_name="Test Region", region_corner="<0, 0, 0>", enabled=True),
        ]
        db = Mock()
        db.query.return_value = query
        self.assertEqual(_resolve_scene_region_binding(db, "scene-1", "Test Region", "<0,0,0>", PARCEL).id, 1)
        self.assertIsNone(_resolve_scene_region_binding(db, "scene-1", "Test Region", "<0,0,0>", ""))

    def test_scene_environment_route_uses_parcel_acl_not_scene_rez_allowlist(self):
        source = inspect.getsource(inrealm.save_scene_placement_and_env)
        self.assertIn("_require_scene_binding_build_access(db, binding, identity)", source)
        self.assertNotIn("_require_scene_rez_avatar", source)
        self.assertIn("_resolve_scene_region_binding(db, scene.id, region_name, region_corner, parcel_uuid)", source)
        request_source = inspect.getsource(inrealm.SaveScenePlacementRequest)
        self.assertIn("region_corner: str = Field", request_source)
        self.assertIn("parcel_uuid: str = Field", request_source)
        self.assertNotIn("if binding is None:\\n        binding = base_q.order_by", source)
        self.assertIn("No unambiguous active InRealm binding for this exact region/corner", source)
        permission_source = inspect.getsource(inrealm.get_parcel_build_permission)
        self.assertIn("region_name: str = Query", permission_source)
        self.assertIn("_active_region_binding_for_parcel_context", permission_source)

    def test_parcel_context_write_allows_builder_on_exact_parcel_binding(self):
        binding = RegionBinding(
            id=1, gateway_id="gateway-1", scene_id="scene-1", parcel_id=PARCEL,
            region_name="Test Region", region_corner="<0, 0, 0>", enabled=True,
        )
        candidates = Mock()
        candidates.filter.return_value = candidates
        candidates.all.return_value = [binding]
        acl = Mock()
        acl.filter.return_value = acl
        acl.one_or_none.return_value = self._access()
        db = Mock()
        db.query.side_effect = [candidates, acl]
        _require_parcel_context_build_access(
            db, PARCEL, SLIdentity(BUILDER, "builder"), "Test Region", "<0, 0, 0>"
        )

    def test_parcel_context_write_does_not_let_parcel_builder_edit_region_wide_scene(self):
        binding = RegionBinding(
            id=1, gateway_id="gateway-1", scene_id="scene-1", parcel_id="",
            region_name="Test Region", region_corner="<0, 0, 0>", enabled=True,
        )
        candidates = Mock()
        candidates.filter.return_value = candidates
        candidates.all.return_value = [binding]
        grant = Mock()
        grant.filter.return_value = grant
        grant.one_or_none.return_value = None
        db = Mock()
        db.query.side_effect = [candidates, grant]
        with self.assertRaises(HTTPException) as caught:
            _require_parcel_context_build_access(
                db, PARCEL, SLIdentity(BUILDER, "builder"), "Test Region", "<0, 0, 0>"
            )
        self.assertEqual(caught.exception.status_code, 403)

    def test_parcel_context_write_allows_exact_region_owner_for_region_wide_scene(self):
        binding = RegionBinding(
            id=1, gateway_id="gateway-1", scene_id="scene-1", parcel_id="",
            region_name="Test Region", region_corner="<0, 0, 0>", enabled=True,
        )
        candidates = Mock()
        candidates.filter.return_value = candidates
        candidates.all.return_value = [binding]
        grant = Mock()
        grant.filter.return_value = grant
        grant.one_or_none.return_value = RegionOwnerGrant(
            id="rog_test", avatar_uuid=STRANGER, region_name="Test Region",
            region_corner="<0, 0, 0>", granted_by_owner_id="owner-console-1", enabled=True,
        )
        db = Mock()
        db.query.side_effect = [candidates, grant]
        _require_parcel_context_build_access(
            db, PARCEL, SLIdentity(STRANGER, "region-owner"), "Test Region", "<0, 0, 0>"
        )

    def test_parcel_context_write_denies_region_corner_mismatch_even_with_parcel_acl(self):
        binding = RegionBinding(
            id=1, gateway_id="gateway-1", scene_id="scene-1", parcel_id="",
            region_name="Test Region", region_corner="<256, 0, 0>", enabled=True,
        )
        candidates = Mock()
        candidates.filter.return_value = candidates
        candidates.all.return_value = [binding]
        db = Mock()
        db.query.return_value = candidates
        with self.assertRaises(HTTPException) as caught:
            _require_parcel_context_build_access(
                db, PARCEL, SLIdentity(BUILDER, "builder"), "Test Region", "<0, 0, 0>"
            )
        self.assertEqual(caught.exception.status_code, 403)

    def test_parcel_context_write_denies_stale_parcel_binding(self):
        binding = RegionBinding(
            id=1, gateway_id="gateway-1", scene_id="scene-1", parcel_id=PARCEL,
            region_name="Old Region", region_corner="<0, 0, 0>", enabled=True,
        )
        candidates = Mock()
        candidates.filter.return_value = candidates
        candidates.all.return_value = [binding]
        parcel_bindings = Mock()
        parcel_bindings.filter.return_value = parcel_bindings
        parcel_bindings.order_by.return_value = parcel_bindings
        parcel_bindings.all.return_value = [binding]
        db = Mock()
        db.query.side_effect = [candidates, parcel_bindings]
        with self.assertRaises(HTTPException) as caught:
            _require_parcel_context_build_access(
                db, PARCEL, SLIdentity(BUILDER, "builder"), "Current Region", "<256, 0, 0>"
            )
        self.assertEqual(caught.exception.status_code, 403)

    def test_parcel_context_write_requires_region_context(self):
        with self.assertRaises(HTTPException) as caught:
            _require_parcel_context_build_access(
                self._db(self._access()), PARCEL, SLIdentity(BUILDER, "builder"), "", ""
            )
        self.assertEqual(caught.exception.status_code, 403)

    def test_instance_mutation_routes_require_region_context(self):
        for route in (
            inrealm.create_parcel_instance, inrealm.copy_parcel_instance,
            inrealm.update_parcel_instance, inrealm.delete_parcel_instance,
            inrealm.delete_owned_item_instances,
        ):
            self.assertIn("_require_parcel_context_build_access", inspect.getsource(route))
        for schema in (inrealm.ParcelInstanceCreate, inrealm.ParcelInstanceUpdate, inrealm.CopyInstanceIn):
            source = inspect.getsource(schema)
            self.assertIn("region_name: str = Field", source)
            self.assertIn("region_corner: str = Field", source)
        with self.assertRaises(ValidationError):
            inrealm.ParcelInstanceCreate(inventory_item_id="item-1")
        with self.assertRaises(ValidationError):
            inrealm.ParcelInstanceUpdate()
        with self.assertRaises(ValidationError):
            inrealm.CopyInstanceIn()

    def test_scene_environment_write_requires_parcel_full_mode_acl(self):
        binding = RegionBinding(
            id=1, gateway_id="gateway-1", scene_id="scene-1",
            parcel_id=PARCEL, region_name="Test Region",
            region_corner="<0, 0, 0>", enabled=True,
        )
        _require_scene_binding_build_access(self._db(self._access()), binding, SLIdentity(BUILDER, "builder"))
        denied_db = Mock()
        acl_query = Mock()
        acl_query.filter.return_value = acl_query
        acl_query.one_or_none.return_value = self._access()
        grant_query = Mock()
        grant_query.filter.return_value = grant_query
        grant_query.one_or_none.return_value = None
        denied_db.query.side_effect = [acl_query, grant_query]
        with self.assertRaises(HTTPException) as caught:
            _require_scene_binding_build_access(denied_db, binding, SLIdentity(STRANGER, "player"))
        self.assertEqual(caught.exception.status_code, 403)

    def test_scene_environment_write_requires_region_owner_for_region_binding(self):
        binding = RegionBinding(
            id=1, gateway_id="gateway-1", scene_id="scene-1",
            parcel_id="", region_name="Test Region",
            region_corner="<0, 0, 0>", enabled=True,
        )
        grant_query = Mock()
        grant_query.filter.return_value = grant_query
        grant_query.one_or_none.return_value = RegionOwnerGrant(
            id="rog_test", avatar_uuid=STRANGER, region_name="Test Region",
            region_corner="<0, 0, 0>", granted_by_owner_id="owner-console-1", enabled=True,
        )
        db = Mock()
        db.query.return_value = grant_query
        _require_scene_binding_build_access(db, binding, SLIdentity(STRANGER, "region-owner"))

        denied_db = Mock()
        denied_query = Mock()
        denied_query.filter.return_value = denied_query
        denied_query.one_or_none.return_value = None
        denied_db.query.return_value = denied_query
        with self.assertRaises(HTTPException) as caught:
            _require_scene_binding_build_access(denied_db, binding, SLIdentity(BUILDER, "builder"))
        self.assertEqual(caught.exception.status_code, 403)

    def test_scene_environment_write_rejects_missing_active_binding(self):
        with self.assertRaises(HTTPException) as caught:
            _require_scene_binding_build_access(self._db(None), None, SLIdentity(OWNER, "owner"))
        self.assertEqual(caught.exception.status_code, 403)

    def test_build_permission_endpoint_grants_owner_and_builder(self):
        owner = get_parcel_build_permission(PARCEL, SLIdentity(OWNER, "owner"), self._db(self._access()), region_name="Test Region", region_corner="<0, 0, 0>")
        builder = get_parcel_build_permission(PARCEL, SLIdentity(BUILDER, "builder"), self._db(self._access()), region_name="Test Region", region_corner="<0, 0, 0>")
        self.assertTrue(owner["managed"])
        self.assertTrue(owner["canBuild"])
        self.assertTrue(builder["canBuild"])

    def test_build_permission_endpoint_denies_stranger_and_disabled_acl(self):
        stranger = get_parcel_build_permission(PARCEL, SLIdentity(STRANGER, "stranger"), self._db(self._access()), region_name="Test Region", region_corner="<0, 0, 0>")
        disabled = get_parcel_build_permission(PARCEL, SLIdentity(OWNER, "owner"), self._db(self._access(enabled=False)), region_name="Test Region", region_corner="<0, 0, 0>")
        self.assertTrue(stranger["managed"])
        self.assertFalse(stranger["canBuild"])
        self.assertTrue(disabled["managed"])
        self.assertFalse(disabled["canBuild"])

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


if __name__ == "__main__":
    unittest.main()
