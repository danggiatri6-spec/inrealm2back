from __future__ import annotations

import hashlib
import unittest

from fastapi import HTTPException

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from unittest.mock import patch

from backend.app.database import Base
from backend.app.models import GatewayCredential, PreviewTicket, RegionBinding, Scene, SceneRevision
from backend.app.routers.sl import _normalize_region_corner, _select_region_binding, region_presence
from backend.app.schemas import RegionPresenceRequest


class RegionBindingResolutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.session = Session(self.engine)
        self.session.add_all([
            Scene(id="scene-wildcard", owner_id="owner-a", title="Wildcard"),
            Scene(id="scene-exact", owner_id="owner-a", title="Exact"),
            GatewayCredential(id="gw-test", owner_id="owner-a", token_hash="a" * 64),
        ])
        self.session.flush()
        self.session.add_all([
            RegionBinding(
                gateway_id="gw-test",
                scene_id="scene-wildcard",
                region_name="",
                region_corner="",
                enabled=True,
            ),
            RegionBinding(
                gateway_id="gw-test",
                scene_id="scene-exact",
                region_name="Home Region",
                region_corner="<256.000000, 512.000000, 0.000000>",
                enabled=True,
            ),
        ])
        self.session.commit()

    def tearDown(self) -> None:
        self.session.close()
        self.engine.dispose()

    def test_corner_normalization_handles_lsl_float_format(self) -> None:
        self.assertEqual(
            _normalize_region_corner("<256.0, 512, 0>"),
            _normalize_region_corner("<256.000000, 512.000000, 0.000000>"),
        )

    def test_exact_region_binding_wins_over_wildcard(self) -> None:
        binding = _select_region_binding(
            self.session, "gw-test", "Home Region", "<256, 512, 0>"
        )
        self.assertEqual(binding.scene_id, "scene-exact")

    def test_wildcard_binding_is_used_when_no_specific_binding_matches(self) -> None:
        binding = _select_region_binding(
            self.session, "gw-test", "Other Region", "<0, 0, 0>"
        )
        self.assertEqual(binding.scene_id, "scene-wildcard")

    def test_private_scene_cannot_issue_sl_visitor_preview_ticket(self) -> None:
        scene = self.session.query(Scene).filter_by(id="scene-wildcard").one()
        scene.status = "published"
        scene.current_revision = 1
        self.session.add(
            SceneRevision(
                scene_id=scene.id,
                revision_number=1,
                manifest_json='{"scene":{"id":"scene-wildcard"}}',
            )
        )
        self.session.commit()
        gateway = self.session.query(GatewayCredential).filter_by(id="gw-test").one()
        body = RegionPresenceRequest(
            region_name="Other Region",
            region_corner="<0, 0, 0>",
            gateway_owner_id="owner-a",
            avatar_id="avatar-private",
        )
        with patch("backend.app.routers.sl.check_rate_scopes"):
            with self.assertRaises(HTTPException) as ctx:
                region_presence(body, gateway=gateway, db=self.session)
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(self.session.query(PreviewTicket).count(), 0)

    def test_gateway_cannot_issue_presence_for_another_owners_scene(self) -> None:
        foreign_scene = Scene(
            id="scene-foreign",
            owner_id="owner-b",
            title="Foreign",
            status="published",
            current_revision=1,
        )
        self.session.add(foreign_scene)
        self.session.flush()
        revision = SceneRevision(
            scene_id=foreign_scene.id,
            revision_number=1,
            manifest_json='{"scene":{"id":"scene-foreign"}}',
        )
        self.session.add(revision)
        self.session.add(
            RegionBinding(
                gateway_id="gw-test",
                scene_id=foreign_scene.id,
                region_name="Foreign Region",
                region_corner="",
                enabled=True,
            )
        )
        self.session.commit()

        gateway = self.session.query(GatewayCredential).filter_by(id="gw-test").one()
        body = RegionPresenceRequest(
            region_name="Foreign Region",
            region_corner="<0, 0, 0>",
            gateway_owner_id="owner-a",
            avatar_id="avatar-test",
        )
        with patch("backend.app.routers.sl.check_rate_scopes"):
            with self.assertRaises(HTTPException) as ctx:
                region_presence(body, gateway=gateway, db=self.session)
        self.assertEqual(getattr(ctx.exception, "status_code", None), 404)
        self.assertEqual(self.session.query(PreviewTicket).count(), 0)

    def test_presence_rate_limit_is_scoped_to_gateway_not_client_supplied_avatar(self) -> None:
        with patch("backend.app.routers.sl.check_rate_scopes") as rate_check:
            with self.assertRaises(HTTPException):
                region_presence(
                    RegionPresenceRequest(
                        region_name="Home Region",
                        region_corner="<256, 512, 0>",
                        gateway_owner_id="owner-a",
                        avatar_id="attacker-controlled-avatar",
                    ),
                    gateway=self.session.query(GatewayCredential).filter_by(id="gw-test").one(),
                    db=self.session,
                )
        rate_check.assert_called_once_with([
            ("presence:{gw-test}:gateway", 300),
            (
                "presence:{gw-test}:avatar:"
                + hashlib.sha256(b"attacker-controlled-avatar").hexdigest(),
                30,
            ),
        ])

    def test_named_binding_does_not_match_a_different_region(self) -> None:
        wildcard = (
            self.session.query(RegionBinding)
            .filter(RegionBinding.scene_id == "scene-wildcard")
            .one()
        )
        self.session.delete(wildcard)
        self.session.commit()
        binding = _select_region_binding(
            self.session, "gw-test", "Other Region", "<0, 0, 0>"
        )
        self.assertIsNone(binding)


if __name__ == "__main__":
    unittest.main()
