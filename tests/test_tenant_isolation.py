from __future__ import annotations

import unittest

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.app.database import Base
from backend.app.models import Scene
from backend.app.routers.scenes import get_scene, list_scenes


class SceneTenantIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.session = Session(self.engine)
        self.session.add_all([
            Scene(id="scene-alpha", owner_id="owner-alpha", title="Alpha"),
            Scene(id="scene-beta", owner_id="owner-beta", title="Beta"),
        ])
        self.session.commit()

    def tearDown(self) -> None:
        self.session.close()
        self.engine.dispose()

    def test_owner_cannot_read_another_owners_scene(self) -> None:
        with self.assertRaises(HTTPException) as ctx:
            get_scene("scene-beta", owner_id="owner-alpha", db=self.session)
        self.assertEqual(ctx.exception.status_code, 404)

    def test_scene_listing_is_scoped_to_authenticated_owner(self) -> None:
        rows = list_scenes(owner_id="owner-alpha", db=self.session)
        self.assertEqual([row.id for row in rows], ["scene-alpha"])


if __name__ == "__main__":
    unittest.main()
