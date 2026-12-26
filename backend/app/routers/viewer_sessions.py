"""Provisioned viewer sessions bound to one attested SL avatar.

Public viewers carry no long-lived shared secret. A viewer presents an opaque
per-session bearer token that only server-side provisioning (the provisioning
key) can mint for an avatar whose ownership was attested out of band; the
backend derives avatar identity exclusively from the stored session row and
supports expiry and explicit revocation.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from ..config import (
    VIEWER_SESSION_MAX_TTL_SECONDS,
    VIEWER_SESSION_MIN_TTL_SECONDS,
    VIEWER_SESSION_TTL_SECONDS,
)
from ..database import get_db
from ..models import ViewerSession
from ..schemas import (
    ViewerSessionCreate,
    ViewerSessionCreated,
    ViewerSessionListOut,
    ViewerSessionOut,
    ViewerSessionRevokeOut,
)
from ..security import hash_token, new_opaque_id, resolve_viewer_session
from .owners import require_provisioning_key

router = APIRouter(tags=["viewer sessions"])

_USERNAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")


def _normalize_avatar_uuid(value: str) -> str:
    try:
        return str(uuid.UUID(value.strip())).lower()
    except (ValueError, AttributeError):
        raise HTTPException(status_code=422, detail="Avatar UUID must be a valid UUID")


def _normalize_username(value: str) -> str:
    username = value.strip().lower()
    if not _USERNAME_RE.fullmatch(username):
        raise HTTPException(status_code=422, detail="Invalid SL username")
    return username


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _session_out(row: ViewerSession) -> ViewerSessionOut:
    return ViewerSessionOut(
        session_id=row.id,
        avatar_uuid=row.avatar_uuid,
        username=row.username,
        label=row.label,
        attestation_ref=row.attestation_ref,
        created_at=row.created_at,
        expires_at=row.expires_at,
        revoked=row.revoked,
        revoked_at=row.revoked_at,
        last_used_at=row.last_used_at,
    )


@router.post(
    "/api/v1/admin/viewer-sessions",
    response_model=ViewerSessionCreated,
    status_code=status.HTTP_201_CREATED,
)
def create_viewer_session(
    body: ViewerSessionCreate,
    _: None = Depends(require_provisioning_key),
    db: Session = Depends(get_db),
) -> ViewerSessionCreated:
    """Mint a viewer session for an avatar whose ownership was attested server-side."""
    avatar_uuid = _normalize_avatar_uuid(body.avatar_uuid)
    username = _normalize_username(body.username)
    ttl = VIEWER_SESSION_TTL_SECONDS if body.ttl_seconds is None else int(body.ttl_seconds)
    if ttl < VIEWER_SESSION_MIN_TTL_SECONDS or ttl > VIEWER_SESSION_MAX_TTL_SECONDS:
        raise HTTPException(
            status_code=422,
            detail=(
                "ttl_seconds must be between "
                f"{VIEWER_SESSION_MIN_TTL_SECONDS} and {VIEWER_SESSION_MAX_TTL_SECONDS}"
            ),
        )
    now = datetime.now(timezone.utc)
    raw_token = new_opaque_id("ivs_", 32)
    row = ViewerSession(
        id=new_opaque_id("vs_"),
        token_hash=hash_token(raw_token),
        avatar_uuid=avatar_uuid,
        username=username,
        label=body.label.strip(),
        attestation_ref=body.attestation_ref.strip(),
        created_at=now,
        expires_at=now + timedelta(seconds=ttl),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return ViewerSessionCreated(**_session_out(row).model_dump(), session_token=raw_token)


@router.get("/api/v1/admin/viewer-sessions", response_model=ViewerSessionListOut)
def list_viewer_sessions(
    avatar_uuid: str | None = Query(default=None, max_length=36),
    _: None = Depends(require_provisioning_key),
    db: Session = Depends(get_db),
) -> ViewerSessionListOut:
    query = db.query(ViewerSession)
    if avatar_uuid:
        query = query.filter(ViewerSession.avatar_uuid == _normalize_avatar_uuid(avatar_uuid))
    rows = query.order_by(ViewerSession.created_at.desc()).limit(200).all()
    return ViewerSessionListOut(sessions=[_session_out(row) for row in rows])


@router.post(
    "/api/v1/admin/viewer-sessions/{session_id}/revoke",
    response_model=ViewerSessionRevokeOut,
)
def revoke_viewer_session(
    session_id: str,
    _: None = Depends(require_provisioning_key),
    db: Session = Depends(get_db),
) -> ViewerSessionRevokeOut:
    row = db.query(ViewerSession).filter(ViewerSession.id == session_id).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Viewer session not found")
    if not row.revoked:
        row.revoked = True
        row.revoked_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(row)
    return ViewerSessionRevokeOut(
        session_id=row.id,
        revoked=row.revoked,
        revoked_at=row.revoked_at or datetime.now(timezone.utc),
    )


@router.get("/api/v1/viewer/session", response_model=ViewerSessionOut)
def get_current_viewer_session(
    row: ViewerSession = Depends(resolve_viewer_session),
) -> ViewerSessionOut:
    """Introspection: the viewer confirms the session is bound to the logged-in avatar."""
    return _session_out(row)


@router.post("/api/v1/viewer/session/sign-out", response_model=ViewerSessionRevokeOut)
def sign_out_viewer_session(
    row: ViewerSession = Depends(resolve_viewer_session),
    db: Session = Depends(get_db),
) -> ViewerSessionRevokeOut:
    if not row.revoked:
        row.revoked = True
        row.revoked_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(row)
    return ViewerSessionRevokeOut(
        session_id=row.id,
        revoked=row.revoked,
        revoked_at=row.revoked_at or datetime.now(timezone.utc),
    )
