"""Durable lifecycle helpers for content-addressed blob uploads."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import update
from sqlalchemy.orm import Session

from ..models import BlobUploadIntent

_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
INTENT_TTL = timedelta(hours=24)
_ALLOWED_TRANSITIONS = {
    "pending": {"stored", "failed"},
    "stored": {"committed", "failed"},
    "committed": set(),
    "failed": set(),
}


def build_upload_intent(
    *,
    intent_id: str,
    sha256: str,
    owner_id: str,
    scene_id: str,
    asset_path: str,
    size_bytes: int,
    media_type: str,
    now: datetime | None = None,
) -> BlobUploadIntent:
    """Build (but do not commit) a durable intent row.

    Callers must commit the pending row before starting object-storage I/O.
    """
    if not _DIGEST_RE.fullmatch(sha256):
        raise ValueError("Invalid SHA-256 digest")
    if size_bytes < 0:
        raise ValueError("Upload size cannot be negative")
    created = now or datetime.now(timezone.utc)
    return BlobUploadIntent(
        id=intent_id,
        sha256=sha256,
        owner_id=owner_id,
        scene_id=scene_id,
        asset_path=asset_path,
        size_bytes=size_bytes,
        media_type=media_type,
        state="pending",
        created_at=created,
        updated_at=created,
        expires_at=created + INTENT_TTL,
    )


def transition_upload_intent(
    db: Session,
    *,
    intent_id: str,
    expected_state: str,
    next_state: str,
    now: datetime | None = None,
) -> bool:
    """Apply one compare-and-swap state transition in the caller's transaction."""
    if next_state not in _ALLOWED_TRANSITIONS.get(expected_state, set()):
        raise ValueError(f"Invalid upload intent transition: {expected_state} -> {next_state}")
    result = db.execute(
        update(BlobUploadIntent)
        .where(
            BlobUploadIntent.id == intent_id,
            BlobUploadIntent.state == expected_state,
        )
        .values(
            state=next_state,
            updated_at=now or datetime.now(timezone.utc),
        )
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1
