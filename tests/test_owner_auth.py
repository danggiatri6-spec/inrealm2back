from __future__ import annotations

import unittest
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.app.database import Base
from backend.app.models import OwnerCredential
from backend.app.routers import owners
from backend.app.schemas import OwnerCredentialCreate
from backend.app.security import hash_token, require_owner


class OwnerCredentialAuthTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.session = Session(self.engine)

    def tearDown(self) -> None:
        self.session.close()
        self.engine.dispose()

    def test_credential_resolves_to_its_owner(self) -> None:
        raw = "irk_test_owner_token"
        self.session.add(
            OwnerCredential(
                id="oc_test_1",
                owner_id="owner-alpha",
                token_hash=hash_token(raw),
                label="test",
            )
        )
        self.session.commit()
        self.assertEqual(require_owner(x_api_key=raw, db=self.session), "owner-alpha")

    def test_revoked_credential_is_rejected(self) -> None:
        raw = "irk_revoked_token"
        self.session.add(
            OwnerCredential(
                id="oc_test_2",
                owner_id="owner-beta",
                token_hash=hash_token(raw),
                revoked=True,
            )
        )
        self.session.commit()
        with self.assertRaises(HTTPException) as ctx:
            require_owner(x_api_key=raw, db=self.session)
        self.assertEqual(ctx.exception.status_code, 401)

    def test_unknown_credential_is_rejected(self) -> None:
        with self.assertRaises(HTTPException) as ctx:
            require_owner(x_api_key="not-a-real-key", db=self.session)
        self.assertEqual(ctx.exception.status_code, 401)

    def test_provisioning_key_is_required_and_owner_key_is_stored_as_hash(self) -> None:
        body = OwnerCredentialCreate(owner_id="owner-gamma", label="primary")
        with patch.object(owners, "PROVISIONING_KEY", "x" * 40):
            with self.assertRaises(HTTPException) as ctx:
                owners.require_provisioning_key(x_provisioning_key="wrong")
            self.assertEqual(ctx.exception.status_code, 401)
            self.assertIsNone(owners.require_provisioning_key(x_provisioning_key="x" * 40))
            result = owners.create_owner_credential(body, None, self.session)

        row = self.session.query(OwnerCredential).filter_by(id=result.credential_id).one()
        self.assertEqual(row.owner_id, "owner-gamma")
        self.assertEqual(row.token_hash, hash_token(result.api_key))
        self.assertNotEqual(row.token_hash, result.api_key)
        self.assertEqual(require_owner(x_api_key=result.api_key, db=self.session), "owner-gamma")

        owners.revoke_owner_credential(result.credential_id, None, self.session)
        with self.assertRaises(HTTPException):
            require_owner(x_api_key=result.api_key, db=self.session)


if __name__ == "__main__":
    unittest.main()
