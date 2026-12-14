"""Token hashing and owner/gateway authentication helpers."""
from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Annotated

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy.orm import Session

from .config import APP_ENV, OWNER_API_KEY
from .database import get_db
from .models import GatewayCredential, OwnerCredential


def new_opaque_id(prefix: str = "", nbytes: int = 16) -> str:
    token = secrets.token_urlsafe(nbytes)
    return f"{prefix}{token}" if prefix else token


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def verify_token(raw: str, expected_hash: str) -> bool:
    return hmac.compare_digest(hash_token(raw), expected_hash)


def require_owner(
    authorization: Annotated[str | None, Header()] = None,
    x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
    db: Session = Depends(get_db),
) -> str:
    """Resolve a per-owner credential; the raw token is never stored in the database."""
    token = None
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    elif x_api_key:
        token = x_api_key.strip()

    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing owner credentials")

    # Compatibility only for local development; production never accepts a shared static key.
    if APP_ENV != "production" and OWNER_API_KEY and hmac.compare_digest(token, OWNER_API_KEY):
        return "local-owner"

    credential = (
        db.query(OwnerCredential)
        .filter(OwnerCredential.token_hash == hash_token(token))
        .one_or_none()
    )
    if credential is None or credential.revoked:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or revoked owner credentials")
    return credential.owner_id


def resolve_gateway(
    x_inrealm_gateway: Annotated[str | None, Header(alias="X-InRealm-Gateway")] = None,
    db: Session = Depends(get_db),
) -> GatewayCredential:
    if not x_inrealm_gateway:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing gateway credential")
    token_hash = hash_token(x_inrealm_gateway)
    gateway = db.query(GatewayCredential).filter(GatewayCredential.token_hash == token_hash).one_or_none()
    if gateway is None or gateway.revoked:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or revoked gateway credential")
    return gateway
