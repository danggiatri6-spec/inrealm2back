"""Token hashing and owner/gateway/viewer-session authentication helpers."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy.orm import Session

from .database import get_db
from .models import GatewayCredential, OwnerCredential, ViewerSession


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
    """Resolve a per-owner credential; the raw token is never stored in the database.

    Only owner credentials provisioned through the admin API (stored as SHA-256
    hashes in ``owner_credentials``) are accepted. There is no shared/static
    development key and no environment-variable fallback: when no credential is
    presented or it is unknown/revoked, the request is rejected with 401.
    """
    token = None
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    elif x_api_key:
        token = x_api_key.strip()

    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing owner credentials")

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



@dataclass(frozen=True)
class SLIdentity:
    """SL avatar identity derived from a server-side viewer session row."""

    avatar_uuid: str
    username: str
    session_id: str = ""


def _as_utc(value: datetime | None) -> datetime | None:
    """SQLite returns naive datetimes; treat stored values as UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _extract_bearer_or_viewer_token(authorization: str | None, x_viewer_session: str | None) -> str:
    if authorization and authorization.lower().startswith("bearer "):
        candidate = authorization[7:].strip()
        if candidate:
            return candidate
    if x_viewer_session:
        return x_viewer_session.strip()
    return ""


def resolve_viewer_session(
    authorization: Annotated[str | None, Header()] = None,
    x_viewer_session: Annotated[str | None, Header(alias="X-InRealm-Viewer-Session")] = None,
    db: Session = Depends(get_db),
) -> ViewerSession:
    """Resolve a server-issued viewer session token.

    Only opaque per-session tokens minted by trusted provisioning
    (``POST /api/v1/admin/viewer-sessions``) are accepted. Missing, unknown,
    revoked and expired tokens are all rejected with 401. Client-asserted
    avatar UUID / username headers are ignored on purpose.
    """
    token = _extract_bearer_or_viewer_token(authorization, x_viewer_session)
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing viewer session token")
    if len(token) > 512:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid viewer session token")
    row = db.query(ViewerSession).filter(ViewerSession.token_hash == hash_token(token)).one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid viewer session token")
    if row.revoked:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Viewer session has been revoked")
    if _as_utc(row.expires_at) <= datetime.now(timezone.utc):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Viewer session has expired")
    return row


def require_sl_avatar(
    authorization: Annotated[str | None, Header()] = None,
    x_viewer_session: Annotated[str | None, Header(alias="X-InRealm-Viewer-Session")] = None,
    db: Session = Depends(get_db),
) -> SLIdentity:
    """Authenticate an SL avatar exclusively through a server-issued viewer session.

    Removed the previous shared-HMAC design (a long-lived secret embedded in the
    public viewer could be extracted and used to sign arbitrary avatar UUIDs)
    and the development fallback that trusted unsigned identity headers. Now:

    * the avatar UUID and username come from the ``viewer_sessions`` row that
      the bearer token hashes to, never from ``X-InRealm-SL-*`` headers;
    * only provisioning-key holders can mint a session, bound to an attested
      avatar, with a bounded TTL and explicit revocation;
    * when no valid session exists the endpoint fails closed with 401, so
      purchase/inventory/parcel APIs cannot be reached with a self-asserted UUID.
    """
    row = resolve_viewer_session(
        authorization=authorization, x_viewer_session=x_viewer_session, db=db
    )
    now = datetime.now(timezone.utc)
    last_used = _as_utc(row.last_used_at)
    if last_used is None or last_used < now - timedelta(minutes=5):
        row.last_used_at = now
        db.commit()
    return SLIdentity(avatar_uuid=row.avatar_uuid, username=row.username, session_id=row.id)
