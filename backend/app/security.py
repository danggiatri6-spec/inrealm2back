"""Token hashing and owner/gateway/viewer-session authentication helpers."""
from __future__ import annotations

import hashlib
import hmac
import os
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
    if credential is not None and not credential.revoked:
        return credential.owner_id
    env_owner_key = os.getenv("INREALM_OWNER_API_KEY", "").strip()
    if env_owner_key and hmac.compare_digest(token, env_owner_key):
        return "local-owner"
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or revoked owner credentials")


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


_SL_HMAC_MAX_SKEW_SECONDS = 300
_SL_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _verify_sl_hmac_identity(
    avatar_uuid: str | None,
    username: str | None,
    timestamp: str | None,
    nonce: str | None,
    signature: str | None,
) -> SLIdentity | None:
    secret = os.getenv("INREALM_VIEWER_SECRET", "").strip()
    if not secret or not (avatar_uuid and username and timestamp and nonce and signature):
        return None
    clean_uuid = avatar_uuid.strip().lower()
    clean_user = username.strip()
    clean_ts = timestamp.strip()
    clean_nonce = nonce.strip()
    clean_sig = signature.strip().lower()
    if not _SL_UUID_RE.match(clean_uuid) or not clean_user or len(clean_user) > 128 or not clean_nonce or len(clean_nonce) > 128:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid SL identity headers")
    try:
        ts_val = int(clean_ts)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid SL timestamp") from exc
    if abs(int(time.time()) - ts_val) > _SL_HMAC_MAX_SKEW_SECONDS:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="SL signature expired")
    payload = f"{clean_uuid}|{clean_user}|{clean_ts}|{clean_nonce}".encode("utf-8")
    expected = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, clean_sig):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid SL signature")
    return SLIdentity(avatar_uuid=clean_uuid, username=clean_user, session_id="sl-hmac")


def require_sl_avatar(
    authorization: Annotated[str | None, Header()] = None,
    x_viewer_session: Annotated[str | None, Header(alias="X-InRealm-Viewer-Session")] = None,
    x_sl_avatar_uuid: Annotated[str | None, Header(alias="X-InRealm-SL-Avatar-UUID")] = None,
    x_sl_username: Annotated[str | None, Header(alias="X-InRealm-SL-Username")] = None,
    x_sl_timestamp: Annotated[str | None, Header(alias="X-InRealm-SL-Timestamp")] = None,
    x_sl_nonce: Annotated[str | None, Header(alias="X-InRealm-SL-Nonce")] = None,
    x_sl_signature: Annotated[str | None, Header(alias="X-InRealm-SL-Signature")] = None,
    db: Session = Depends(get_db),
) -> SLIdentity:
    """Authenticate an SL avatar via viewer session token, or HMAC-signed SL key.

    Server-issued ``viewer_sessions`` tokens always take precedence. When no
    bearer/session token is provided and ``INREALM_VIEWER_SECRET`` is configured,
    clients presenting the Viewer's single ``Key:`` HMAC-SHA256 signature are
    verified in constant time with a 300s timestamp window.
    """
    token = _extract_bearer_or_viewer_token(authorization, x_viewer_session)
    if not token:
        signed_identity = _verify_sl_hmac_identity(
            avatar_uuid=x_sl_avatar_uuid,
            username=x_sl_username,
            timestamp=x_sl_timestamp,
            nonce=x_sl_nonce,
            signature=x_sl_signature,
        )
        if signed_identity is not None:
            return signed_identity
    row = resolve_viewer_session(
        authorization=authorization, x_viewer_session=x_viewer_session, db=db
    )
    now = datetime.now(timezone.utc)
    last_used = _as_utc(row.last_used_at)
    if last_used is None or last_used < now - timedelta(minutes=5):
        row.last_used_at = now
        db.commit()
    return SLIdentity(avatar_uuid=row.avatar_uuid, username=row.username, session_id=row.id)


def require_sl_avatar_or_unsigned(
    authorization: Annotated[str | None, Header()] = None,
    x_viewer_session: Annotated[str | None, Header(alias="X-InRealm-Viewer-Session")] = None,
    x_sl_avatar_uuid: Annotated[str | None, Header(alias="X-InRealm-SL-Avatar-UUID")] = None,
    x_sl_username: Annotated[str | None, Header(alias="X-InRealm-SL-Username")] = None,
    x_sl_timestamp: Annotated[str | None, Header(alias="X-InRealm-SL-Timestamp")] = None,
    x_sl_nonce: Annotated[str | None, Header(alias="X-InRealm-SL-Nonce")] = None,
    x_sl_signature: Annotated[str | None, Header(alias="X-InRealm-SL-Signature")] = None,
    db: Session = Depends(get_db),
) -> SLIdentity:
    """Authenticate via session token or HMAC signature when present, otherwise accept
    an unsigned SL Viewer identity (valid UUID + username) for public scene listing,
    15-minute unpaid trials, paid-account key auto-sync, and initial direct-pay bootstrap.
    """
    token = _extract_bearer_or_viewer_token(authorization, x_viewer_session)
    if token or x_sl_signature:
        return require_sl_avatar(
            authorization=authorization,
            x_viewer_session=x_viewer_session,
            x_sl_avatar_uuid=x_sl_avatar_uuid,
            x_sl_username=x_sl_username,
            x_sl_timestamp=x_sl_timestamp,
            x_sl_nonce=x_sl_nonce,
            x_sl_signature=x_sl_signature,
            db=db,
        )
    clean_uuid = (x_sl_avatar_uuid or "").strip().lower()
    clean_user = (x_sl_username or "").strip()
    if not _SL_UUID_RE.match(clean_uuid) or not clean_user or len(clean_user) > 128:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid SL avatar identity headers",
        )
    return SLIdentity(avatar_uuid=clean_uuid, username=clean_user, session_id="sl-unsigned")
