from __future__ import annotations

import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.app.database import Base
from backend.app.models import Scene, SceneRevision
from backend.app.routers.scenes import create_revision
from backend.app.schemas import RevisionCreate


class SceneRevisionRaceTests(unittest.TestCase):
    def test_publish_fails_closed_when_scene_pack_validator_is_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = create_engine(f"sqlite:///{Path(tmp) / 'validator-unavailable.db'}")
            Base.metadata.create_all(engine)
            try:
                with Session(engine) as db:
                    db.add(Scene(id="scene-validator", owner_id="owner-validator", title="Validator"))
                    db.commit()
                    real_import = __import__

                    def guarded_import(name, *args, **kwargs):
                        if name == "packages.scene_pack.inrealm_scene_pack":
                            raise ImportError("simulated missing validator")
                        return real_import(name, *args, **kwargs)

                    manifest = {
                        "format": "inrealm-scene-pack",
                        "formatVersion": 1,
                        "scene": {"id": "scene-validator", "title": "Validator"},
                        "content": {"models": []},
                    }
                    with patch("builtins.__import__", side_effect=guarded_import):
                        with self.assertRaises(HTTPException) as ctx:
                            create_revision(
                                "scene-validator",
                                RevisionCreate(manifest=manifest),
                                owner_id="owner-validator",
                                db=db,
                            )
                    self.assertEqual(ctx.exception.status_code, 503)
            finally:
                engine.dispose()

    def test_stale_concurrent_publisher_gets_conflict_instead_of_duplicate_revision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = create_engine(f"sqlite:///{Path(tmp) / 'revision-race.db'}")
            Base.metadata.create_all(engine)
            try:
                with Session(engine) as setup:
                    setup.add(Scene(id="scene-race", owner_id="owner-race", title="Race"))
                    setup.commit()

                # Keep a stale identity-map copy in the second session, but
                # release its read transaction before the first publisher writes.
                first = Session(engine, expire_on_commit=False)
                second = Session(engine, expire_on_commit=False)
                try:
                    first.query(Scene).filter_by(id="scene-race").one()
                    second_scene = second.query(Scene).filter_by(id="scene-race").one()
                    self.assertEqual(second_scene.current_revision, 0)
                    second.commit()

                    manifest = {
                        "format": "inrealm-scene-pack",
                        "formatVersion": 1,
                        "scene": {"id": "scene-race", "title": "Race"},
                        "content": {"models": []},
                    }
                    body = RevisionCreate(manifest=manifest)
                    created = create_revision(
                        "scene-race", body, owner_id="owner-race", db=first
                    )
                    self.assertEqual(created.revision_number, 1)

                    with self.assertRaises(HTTPException) as ctx:
                        create_revision(
                            "scene-race", body, owner_id="owner-race", db=second
                        )
                    self.assertEqual(ctx.exception.status_code, 409)
                finally:
                    first.close()
                    second.close()

                with Session(engine) as verify:
                    revisions = (
                        verify.query(SceneRevision)
                        .filter_by(scene_id="scene-race")
                        .all()
                    )
                    scene = verify.get(Scene, "scene-race")
                    self.assertEqual(len(revisions), 1)
                    self.assertEqual(scene.current_revision, 1)
            finally:
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
