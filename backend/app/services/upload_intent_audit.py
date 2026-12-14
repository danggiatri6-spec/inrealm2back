"""Read-only audit of stale durable blob upload intents."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
from typing import Any

from sqlalchemy.orm import Session

from .. import storage
from ..models import Asset, BlobUploadIntent, RevisionAsset
from .digest_lock import digest_lock


def report_stale_upload_intents(
    db: Session,
    *,
    now: datetime | None = None,
    stale_after: timedelta = timedelta(hours=24),
    limit: int = 100,
    after_id: str | None = None,
) -> list[dict[str, Any]]:
    """Inspect stale intents under the writer digest lock; never mutate data."""
    if stale_after <= timedelta(0):
        raise ValueError("stale_after must be positive")
    if not 1 <= limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")
    current = now or datetime.now(timezone.utc)
    if db.bind is not None and db.bind.dialect.name == "sqlite" and current.tzinfo is not None:
        current = current.replace(tzinfo=None)
    cutoff = current - stale_after
    query = db.query(BlobUploadIntent.id).filter(BlobUploadIntent.updated_at <= cutoff)
    if after_id is not None:
        query = query.filter(BlobUploadIntent.id > after_id)
    ids = [row[0] for row in query.order_by(BlobUploadIntent.id).limit(limit).all()]
    report: list[dict[str, Any]] = []

    for intent_id in ids:
        try:
            initial = db.query(BlobUploadIntent).filter(BlobUploadIntent.id == intent_id).one_or_none()
            if initial is None:
                continue
            digest = initial.sha256
            with digest_lock(digest, db_engine=db.get_bind()):
                db.expire_all()
                intent = (
                    db.query(BlobUploadIntent)
                    .filter(BlobUploadIntent.id == intent_id)
                    .one_or_none()
                )
                if intent is None:
                    report.append({"intent_id": intent_id, "status": "disappeared_since_scan"})
                    continue
                if intent.updated_at > cutoff:
                    report.append({"intent_id": intent_id, "status": "changed_since_scan"})
                    continue

                asset_ref = db.query(Asset.id).filter(Asset.sha256 == digest).first() is not None
                revision_ref = (
                    db.query(RevisionAsset.id).filter(RevisionAsset.sha256 == digest).first()
                    is not None
                )
                try:
                    payload = storage.get_bytes(digest)
                except Exception as exc:
                    object_status = "verification_error"
                    error_type = type(exc).__name__
                else:
                    error_type = None
                    if payload is None:
                        object_status = "missing"
                    elif hashlib.sha256(payload).hexdigest() != digest:
                        object_status = "hash_mismatch"
                    else:
                        object_status = "verified"

                entry = {
                    "intent_id": intent.id,
                    "sha256": digest,
                    "state": intent.state,
                    "created_at": intent.created_at.isoformat(),
                    "updated_at": intent.updated_at.isoformat(),
                    "expires_at": intent.expires_at.isoformat(),
                    "asset_reference_exists": asset_ref,
                    "revision_reference_exists": revision_ref,
                    "object_status": object_status,
                }
                if error_type:
                    entry["error_type"] = error_type
                if asset_ref or revision_ref:
                    entry["assessment"] = "referenced_do_not_collect"
                elif intent.state in {"pending", "stored"}:
                    entry["assessment"] = "stale_inflight_requires_reconciliation"
                elif intent.state == "failed" and object_status == "verified":
                    entry["assessment"] = "unreferenced_object_review_only"
                elif intent.state == "committed" and object_status == "verified":
                    entry["assessment"] = "committed_without_reference_review"
                elif object_status == "missing":
                    entry["assessment"] = "intent_without_object_review"
                else:
                    entry["assessment"] = "manual_review"
                report.append(entry)
        except Exception as exc:
            db.rollback()
            report.append({
                "intent_id": intent_id,
                "status": "lock_or_database_error",
                "error_type": type(exc).__name__,
            })
    return report
