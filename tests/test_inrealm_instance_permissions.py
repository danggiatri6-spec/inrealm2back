"""Unit tests for per-avatar parcel instance visibility and edit permissions."""
from __future__ import annotations

import unittest
from datetime import datetime, timezone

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

    def test_internal_delivery_response_keeps_owner_permissions(self) -> None:
        result = inrealm._instance_out(self.row)
        self.assertTrue(result["allowCopy"])
        self.assertTrue(result["canModify"])


if __name__ == "__main__":
    unittest.main()
