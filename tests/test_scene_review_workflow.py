from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.app.database import Base
from backend.app.models import Scene
from backend.app.routers.scenes import (
    approve_scene_review,
    create_revision,
    list_scenes_pending_review,
    submit_scene_for_review,
    update_scene,
)
from backend.app.schemas import RevisionCreate, SceneUpdate


def make_db(path: Path):
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    return engine


class SceneReviewWorkflowTests(unittest.TestCase):
    def test_owner_can_submit_revision_for_review_but_cannot_publish(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = make_db(Path(tmp) / "review-submit.db")
            try:
                with Session(engine) as db:
                    db.add(Scene(
                        id="scene-review",
                        owner_id="owner-review",
                        title="Review Scene",
                        status="draft",
                        current_revision=1,
                    ))
                    db.commit()

                    submitted = submit_scene_for_review(
                        "scene-review",
                        owner_id="owner-review",
                        db=db,
                    )
                    self.assertEqual(submitted.status, "pending_review")

                    # SceneUpdate deliberately has no status field; an owner
                    # cannot publish by sending status="published" to PATCH.
                    with self.assertRaises(ValidationError):
                        SceneUpdate(title="Edited while pending", status="published")
                    body = SceneUpdate(title="Edited while pending")
                    self.assertFalse(hasattr(body, "status"))
                    updated = update_scene(
                        "scene-review",
                        body,
                        owner_id="owner-review",
                        db=db,
                    )
                    self.assertEqual(updated.status, "pending_review")
            finally:
                engine.dispose()

    def test_only_admin_approval_transitions_pending_review_to_published(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = make_db(Path(tmp) / "review-approve.db")
            try:
                with Session(engine) as db:
                    db.add(Scene(
                        id="scene-pending",
                        owner_id="owner-review",
                        title="Pending Scene",
                        status="pending_review",
                        current_revision=1,
                    ))
                    db.add(Scene(
                        id="scene-draft",
                        owner_id="owner-review",
                        title="Draft Scene",
                        status="draft",
                        current_revision=1,
                    ))
                    db.commit()

                    queue = list_scenes_pending_review(None, db=db)
                    self.assertEqual([scene.id for scene in queue], ["scene-pending"])

                    approved = approve_scene_review(
                        "scene-pending",
                        _=None,
                        db=db,
                    )
                    self.assertEqual(approved.status, "published")

                    with self.assertRaises(HTTPException) as caught:
                        approve_scene_review(
                            "scene-draft",
                            _=None,
                            db=db,
                        )
                    self.assertEqual(caught.exception.status_code, 409)
            finally:
                engine.dispose()

    def test_first_scene_pack_revision_enters_pending_review_automatically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = make_db(Path(tmp) / "first-import-review.db")
            try:
                with Session(engine) as db:
                    db.add(Scene(
                        id="scene-imported-from-imago",
                        owner_id="owner-review",
                        title="Imported Scene",
                        status="draft",
                        current_revision=0,
                    ))
                    db.commit()
                    manifest = {
                        "format": "inrealm-scene-pack",
                        "formatVersion": 1,
                        "scene": {"id": "scene-imported-from-imago", "title": "Imported Scene"},
                        "content": {"models": []},
                    }
                    created = create_revision(
                        "scene-imported-from-imago",
                        RevisionCreate(manifest=manifest),
                        owner_id="owner-review",
                        db=db,
                    )
                    self.assertEqual(created.revision_number, 1)
                with Session(engine) as verify:
                    scene = verify.get(Scene, "scene-imported-from-imago")
                    self.assertEqual(scene.status, "pending_review")
            finally:
                engine.dispose()

    def test_new_revision_of_published_scene_returns_to_pending_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = make_db(Path(tmp) / "revision-review.db")
            try:
                with Session(engine) as db:
                    db.add(Scene(
                        id="scene-live",
                        owner_id="owner-review",
                        title="Live Scene",
                        status="published",
                        current_revision=1,
                    ))
                    db.commit()

                    manifest = {
                        "format": "inrealm-scene-pack",
                        "formatVersion": 1,
                        "scene": {"id": "scene-live", "title": "Live Scene"},
                        "content": {"models": []},
                    }
                    created = create_revision(
                        "scene-live",
                        RevisionCreate(manifest=manifest),
                        owner_id="owner-review",
                        db=db,
                    )
                    self.assertEqual(created.revision_number, 2)

                with Session(engine) as verify:
                    scene = verify.get(Scene, "scene-live")
                    self.assertEqual(scene.current_revision, 2)
                    self.assertEqual(scene.status, "pending_review")
            finally:
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
