"""Unit tests for per-avatar parcel instance visibility and edit permissions."""
from __future__ import annotations

import unittest
from unittest.mock import Mock
import hashlib
import hmac
from datetime import datetime, timezone

from fastapi import HTTPException

from backend.app.models import InRealmParcelInstance
from backend.app.routers import inrealm


class TestInRealmParcelInstancePermissions(unittest.TestCase):
    def setUp(self) -> None:
        self.row = InRealmParcelInstance(
            id="ins_example",
            parcel_uuid="0524ce55-3a9f-4c45-b506-a66166d799f8",
            owner_avatar_uuid="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            inventory_item_id="inv_example",
            asset_id="asset_example",
            asset_url="https://cdn.example.test/decor.glb",
            name="Decor",
            allow_copy=True,
            position_json="[0.0,0.0,0.0]",
            rotation_json="[0.0,0.0,0.0]",
            scale_json="[1.0,1.0,1.0]",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )

    def test_owner_receives_copy_and_modify_permissions(self) -> None:
        result = inrealm._instance_out(self.row, self.row.owner_avatar_uuid)
        self.assertTrue(result["allowCopy"])
        self.assertTrue(result["canModify"])
        self.assertEqual(result["ownedItemId"], "inv_example")

    def test_other_avatar_can_view_but_cannot_copy_or_modify(self) -> None:
        result = inrealm._instance_out(self.row, "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
        self.assertFalse(result["allowCopy"])
        self.assertFalse(result["canModify"])
        self.assertEqual(result["ownedItemId"], "")
        self.assertNotIn("ownerAvatarUuid", result)

    def test_player_can_view_parcel_instances_without_build_permission(self) -> None:
        db = Mock()
        db.query.return_value.filter.return_value.order_by.return_value.all.return_value = [self.row]
        player = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"

        result = inrealm.list_parcel_instances(
            self.row.parcel_uuid,
            inrealm.SLIdentity(player, "player"),
            db,
        )

        self.assertEqual(result["parcelUuid"], self.row.parcel_uuid)
        self.assertEqual(len(result["instances"]), 1)
        visible = result["instances"][0]
        self.assertEqual(visible["id"], self.row.id)
        self.assertFalse(visible["canModify"])
        self.assertFalse(visible["allowCopy"])
        self.assertEqual(visible["ownedItemId"], "")
        self.assertNotIn("ownerAvatarUuid", visible)

    def test_checkout_entitlement_signature_is_verified(self) -> None:
        original_secret = inrealm.INREALM_CHECKOUT_SECRET
        inrealm.INREALM_CHECKOUT_SECRET = "checkout-secret-" + ("x" * 40)
        payload = "purchase-123|alice.resident|asset-1|https://cdn.example.test/a.glb|Decor|decor|1"
        signature = hmac.new(
            inrealm.INREALM_CHECKOUT_SECRET.encode("utf-8"),
            payload.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        try:
            inrealm._verify_checkout_signature(signature, payload)
            with self.assertRaises(HTTPException):
                inrealm._verify_checkout_signature("0" * 64, payload)
        finally:
            inrealm.INREALM_CHECKOUT_SECRET = original_secret

    def test_production_asset_host_allowlist(self) -> None:
        original_env = inrealm.APP_ENV
        original_hosts = inrealm.ASSET_ALLOWED_HOSTS
        inrealm.APP_ENV = "production"
        inrealm.ASSET_ALLOWED_HOSTS = {"cdn.example.test"}
        try:
            inrealm._validate_asset_url("https://cdn.example.test/decor.glb")
            with self.assertRaises(Exception):
                inrealm._validate_asset_url("https://untrusted.example.test/decor.glb")
        finally:
            inrealm.APP_ENV = original_env
            inrealm.ASSET_ALLOWED_HOSTS = original_hosts

    def test_internal_delivery_response_keeps_owner_permissions(self) -> None:
        result = inrealm._instance_out(self.row)
        self.assertTrue(result["allowCopy"])
        self.assertTrue(result["canModify"])


if __name__ == "__main__":
    unittest.main()
