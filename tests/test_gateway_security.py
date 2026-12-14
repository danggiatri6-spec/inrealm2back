from __future__ import annotations

import unittest

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.app.database import Base
from backend.app.models import GatewayCredential, Scene
from backend.app.routers.gateways import create_binding, revoke_gateway
from backend.app.schemas import BindingCreate
from backend.app.security import hash_token, resolve_gateway


class GatewaySecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.session = Session(self.engine)
        self.raw_token = "gtk_gateway_revoke_test_token"
        self.gateway = GatewayCredential(
            id="gw-owner-a",
            owner_id="owner-a",
            token_hash=hash_token(self.raw_token),
            label="SL region gateway",
        )
        self.session.add_all([
            self.gateway,
            Scene(id="scene-owner-a", owner_id="owner-a", title="Owner A"),
            Scene(id="scene-owner-b", owner_id="owner-b", title="Owner B"),
        ])
        self.session.commit()

    def tearDown(self) -> None:
        self.session.close()
        self.engine.dispose()

    def test_gateway_revocation_invalidates_existing_token_immediately(self) -> None:
        self.assertEqual(
            resolve_gateway(x_inrealm_gateway=self.raw_token, db=self.session).id,
            "gw-owner-a",
        )
        result = revoke_gateway("gw-owner-a", owner_id="owner-a", db=self.session)
        self.assertTrue(result.revoked)
        with self.assertRaises(HTTPException) as ctx:
            resolve_gateway(x_inrealm_gateway=self.raw_token, db=self.session)
        self.assertEqual(ctx.exception.status_code, 401)

    def test_owner_cannot_bind_own_gateway_to_another_owners_scene(self) -> None:
        body = BindingCreate(
            gateway_id="gw-owner-a",
            scene_id="scene-owner-b",
            region_name="Foreign Region",
        )
        with self.assertRaises(HTTPException) as ctx:
            create_binding(body, owner_id="owner-a", db=self.session)
        self.assertEqual(ctx.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
