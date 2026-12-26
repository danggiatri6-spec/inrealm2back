"""Unit tests for one-click Rez Scene auto-unbinding of previous parcels."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("INREALM_ENV", "test")

try:
    from fastapi.testclient import TestClient  # noqa: F401
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from backend.app.database import Base
    from backend.app.models import GatewayCredential, RegionBinding, Scene
    from backend.app.routers.gateways import OwnerRezSceneRequest, owner_rez_scene_auto_unbind
    from backend.app.security import hash_token

    HAS_DEPS = True
except ImportError:
    HAS_DEPS = False


@unittest.skipUnless(HAS_DEPS, "backend runtime dependencies not installed")
class RezSceneAutoUnbindTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:", future=True)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, future=True)
        self.db = self.Session()
        self.scene = Scene(
            id="scene_test_rez",
            owner_id="local-owner",
            title="Test Island",
            status="published",
            current_revision=1,
        )
        self.db.add(self.scene)
        self.db.commit()

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()

    def test_rez_at_new_parcel_auto_unbinds_previous_parcel_without_manual_gateway(self) -> None:
        first = owner_rez_scene_auto_unbind(
            OwnerRezSceneRequest(
                scene_id="scene_test_rez",
                region_name="Halosaur",
                parcel_id="parcel-a",
                avatar_name="Alice Resident",
            ),
            owner_id="local-owner",
            db=self.db,
        )
        self.assertEqual(first["unbound_bindings"], [])
        self.assertTrue(first["binding"]["enabled"])
        self.assertEqual(first["binding"]["parcel_id"], "parcel-a")
        self.assertEqual(self.db.query(GatewayCredential).count(), 1)

        second = owner_rez_scene_auto_unbind(
            OwnerRezSceneRequest(
                scene_id="scene_test_rez",
                region_name="Halosaur",
                parcel_id="parcel-b",
                avatar_name="Alice Resident",
            ),
            owner_id="local-owner",
            db=self.db,
        )
        self.assertEqual(len(second["unbound_bindings"]), 1)
        self.assertEqual(second["unbound_bindings"][0]["parcel_id"], "parcel-a")
        enabled_rows = (
            self.db.query(RegionBinding)
            .filter(RegionBinding.scene_id == "scene_test_rez", RegionBinding.enabled.is_(True))
            .all()
        )
        self.assertEqual(len(enabled_rows), 1)
        self.assertEqual(enabled_rows[0].parcel_id, "parcel-b")

    def test_re_rezzing_previous_parcel_reactivates_it_and_unbinds_current(self) -> None:
        owner_rez_scene_auto_unbind(
            OwnerRezSceneRequest(scene_id="scene_test_rez", region_name="R1", parcel_id="p1"),
            owner_id="local-owner",
            db=self.db,
        )
        owner_rez_scene_auto_unbind(
            OwnerRezSceneRequest(scene_id="scene_test_rez", region_name="R2", parcel_id="p2"),
            owner_id="local-owner",
            db=self.db,
        )
        third = owner_rez_scene_auto_unbind(
            OwnerRezSceneRequest(scene_id="scene_test_rez", region_name="R1", parcel_id="p1"),
            owner_id="local-owner",
            db=self.db,
        )
        self.assertEqual(third["binding"]["region_name"], "R1")
        self.assertEqual(third["unbound_bindings"][0]["region_name"], "R2")
        self.assertEqual(
            self.db.query(RegionBinding).filter(RegionBinding.enabled.is_(True)).count(),
            1,
        )


if __name__ == "__main__":
    unittest.main()
