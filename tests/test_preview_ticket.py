from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.app.database import Base
from backend.app.models import GatewayCredential, PreviewTicket, Scene, SceneRevision
from backend.app.routers.preview import preview_bootstrap
from backend.app.security import hash_token


class PreviewTicketTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.session = Session(self.engine)
        self.raw_ticket = "tkt_one_time_test_token"
        scene = Scene(id="scene-preview", owner_id="owner-preview", title="Preview Scene", visibility="unlisted", status="published")
        self.session.add(scene)
        self.session.add(GatewayCredential(id="gateway-preview", owner_id="owner-preview", token_hash="g" * 64))
        self.session.flush()
        self.session.add(
            SceneRevision(
                scene_id=scene.id,
                revision_number=1,
                manifest_json=json.dumps({"format": "inrealm-scene-pack", "formatVersion": 1}),
            )
        )
        self.session.add(
            PreviewTicket(
                id="pt-preview",
                ticket_hash=hash_token(self.raw_ticket),
                scene_id=scene.id,
                revision_number=1,
                avatar_id="sl-avatar",
                gateway_id="gateway-preview",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                redeemed=False,
            )
        )
        self.session.commit()

    def tearDown(self) -> None:
        self.session.close()
        self.engine.dispose()

    def test_expired_ticket_cannot_be_redeemed(self) -> None:
        row = self.session.query(PreviewTicket).filter_by(id="pt-preview").one()
        row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        self.session.commit()

        with self.assertRaises(HTTPException) as ctx:
            preview_bootstrap(self.raw_ticket, db=self.session)
        self.assertEqual(ctx.exception.status_code, 404)
        self.session.refresh(row)
        self.assertFalse(row.redeemed)


    def test_ticket_is_expired_at_the_exact_expiry_instant(self) -> None:
        row = self.session.query(PreviewTicket).filter_by(id="pt-preview").one()
        exact_expiry = datetime(2030, 1, 1, tzinfo=timezone.utc)
        row.expires_at = exact_expiry
        self.session.commit()

        with patch("backend.app.routers.preview.datetime") as clock:
            clock.now.return_value = exact_expiry
            clock.timezone = timezone
            with self.assertRaises(HTTPException) as ctx:
                preview_bootstrap(self.raw_ticket, db=self.session)
        self.assertEqual(ctx.exception.status_code, 404)
        self.session.refresh(row)
        self.assertFalse(row.redeemed)

    def test_ticket_expiring_between_lookup_and_atomic_claim_is_rejected(self) -> None:
        real_session = self.session

        class ExpireBeforeClaim:
            def __getattr__(self, name):
                return getattr(real_session, name)

            def execute(self, statement, *args, **kwargs):
                # Simulate expiry after the initial read but immediately before
                # the conditional UPDATE reaches the database.
                row = real_session.query(PreviewTicket).filter_by(id="pt-preview").one()
                row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
                real_session.commit()
                return real_session.execute(statement, *args, **kwargs)

        with self.assertRaises(HTTPException) as ctx:
            preview_bootstrap(self.raw_ticket, db=ExpireBeforeClaim())
        self.assertEqual(ctx.exception.status_code, 404)
        row = real_session.query(PreviewTicket).filter_by(id="pt-preview").one()
        self.assertFalse(row.redeemed)

    def test_revoked_gateway_cannot_redeem_existing_preview_ticket(self) -> None:
        gateway = self.session.query(GatewayCredential).filter_by(id="gateway-preview").one()
        gateway.revoked = True
        self.session.commit()

        with patch("backend.app.routers.preview.storage.get_bytes") as get_bytes:
            with self.assertRaises(HTTPException) as ctx:
                preview_bootstrap(self.raw_ticket, db=self.session)
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(self.session.query(PreviewTicket).filter_by(id="pt-preview").one().redeemed, False)
        get_bytes.assert_not_called()

    def test_revoking_an_unrelated_gateway_does_not_invalidate_ticket(self) -> None:
        self.session.add(
            GatewayCredential(
                id="gateway-unrelated",
                owner_id="owner-preview",
                token_hash="u" * 64,
                revoked=True,
            )
        )
        self.session.commit()

        result = preview_bootstrap(self.raw_ticket, db=self.session)
        self.assertEqual(result.scene_id, "scene-preview")
        self.assertTrue(
            self.session.query(PreviewTicket).filter_by(id="pt-preview").one().redeemed
        )

    def test_private_or_unpublished_scene_cannot_redeem_existing_ticket(self) -> None:
        scene = self.session.query(Scene).filter_by(id="scene-preview").one()
        for field, value in (("visibility", "private"), ("status", "draft")):
            with self.subTest(field=field):
                scene.visibility = "unlisted"
                scene.status = "published"
                setattr(scene, field, value)
                self.session.commit()
                with self.assertRaises(HTTPException) as ctx:
                    preview_bootstrap(self.raw_ticket, db=self.session)
                self.assertEqual(ctx.exception.status_code, 404)
                ticket = self.session.query(PreviewTicket).filter_by(id="pt-preview").one()
                self.assertFalse(ticket.redeemed)

    def test_ticket_can_be_redeemed_only_once(self) -> None:
        result = preview_bootstrap(self.raw_ticket, db=self.session)
        self.assertEqual(result.scene_id, "scene-preview")
        self.assertEqual(result.revision_number, 1)

        with self.assertRaises(HTTPException) as ctx:
            preview_bootstrap(self.raw_ticket, db=self.session)
        self.assertEqual(ctx.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
