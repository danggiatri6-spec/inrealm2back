"""Token hashing and owner/gateway authentication helpers."""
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

from .config import INREALM_VIEWER_SECRET
from .database import get_db
from .models import GatewayCredential, OwnerCredential, InRealmSLRequestNonce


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
    avatar_uuid: str
    username: str


def require_sl_avatar(
    x_avatar_uuid: Annotated[str | None, Header(alias="X-InRealm-SL-Avatar-UUID")] = None,
    x_username: Annotated[str | None, Header(alias="X-InRealm-SL-Username")] = None,
    x_timestamp: Annotated[str | None, Header(alias="X-InRealm-SL-Timestamp")] = None,
    x_signature: Annotated[str | None, Header(alias="X-InRealm-SL-Signature")] = None,
    x_nonce: Annotated[str | None, Header(alias="X-InRealm-SL-Nonce")] = None,
    db: Session = Depends(get_db),
) -> SLIdentity:
    """Authenticate the viewer's SL identity assertion and reject signed-request replay."""
    if not x_avatar_uuid or not x_username:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing SL avatar identity")
    try:
        avatar_uuid = str(uuid.UUID(x_avatar_uuid.strip())).lower()
    except (ValueError, AttributeError):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid SL avatar UUID")

    username = x_username.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", username):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid SL username")

    if INREALM_VIEWER_SECRET:
        if not x_timestamp or not x_signature or not x_nonce:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing signed SL identity headers")
        try:
            timestamp = int(x_timestamp)
        except (TypeError, ValueError):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid SL signature timestamp")
        if abs(int(time.time()) - timestamp) > 300:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Expired SL identity signature")
        nonce = x_nonce.strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,96}", nonce):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid SL request nonce")
        message = f"{avatar_uuid}|{username}|{timestamp}|{nonce}".encode("utf-8")
        expected = hmac.new(INREALM_VIEWER_SECRET.encode("utf-8"), message, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, x_signature.strip().lower()):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid SL identity signature")
        db.query(InRealmSLRequestNonce).filter(
            InRealmSLRequestNonce.created_at < datetime.now(timezone.utc) - timedelta(minutes=10)
        ).delete(synchronize_session=False)
        db.add(InRealmSLRequestNonce(avatar_uuid=avatar_uuid, nonce=nonce))
        try:
            db.commit()
        except Exception as exc:
            db.rollback()
            # A repeated (avatar, nonce) pair is a replay, not a transient auth failure.
            from sqlalchemy.exc import IntegrityError
            if isinstance(exc, IntegrityError):
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Replayed SL request") from exc
            raise

    return SLIdentity(avatar_uuid=avatar_uuid, username=username)
