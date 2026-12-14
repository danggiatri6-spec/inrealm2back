"""Lock-aware, report-only orphan review for intent-tracked blobs.

This module intentionally has no delete operation. It identifies candidates
only after rechecking references and intents under the same digest lock used
by every reference-creating path.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
from typing import Any

from sqlalchemy.orm import Session

from .. import storage
from ..models import Asset, BlobUploadIntent, RevisionAsset
from .digest_lock import digest_lock

DEFAULT_GRACE_PERIOD = timedelta(days=7)


def report_intent_backed_orphans(
    db: Session,
    *,
    now: datetime | None = None,
    grace_period: timedelta = DEFAULT_GRACE_PERIOD,
    max_candidates: int = 100,
    after_digest: str | None = None,
) -> list[dict[str, Any]]:
    """Return a read-only report; never delete or mutate a blob or intent."""
    if grace_period <= timedelta(0):
        raise ValueError("Grace period must be positive")
    if max_candidates < 1 or max_candidates > 1000:
        raise ValueError("max_candidates must be between 1 and 1000")
    current = now or datetime.now(timezone.utc)
    if db.bind is not None and db.bind.dialect.name == "sqlite" and current.tzinfo is not None:
        current = current.replace(tzinfo=None)
    cutoff = current - grace_period
    if after_digest is not None and (len(after_digest) != 64 or any(c not in "0123456789abcdef" for c in after_digest)):
        raise ValueError("after_digest must be a lowercase SHA-256 digest")
    candidate_query = db.query(BlobUploadIntent.sha256).distinct()
    if after_digest is not None:
        candidate_query = candidate_query.filter(BlobUploadIntent.sha256 > after_digest)
    candidate_rows = candidate_query.order_by(BlobUploadIntent.sha256).limit(max_candidates).all()
    report: list[dict[str, Any]] = []

    for (digest,) in candidate_rows:
        try:
            with digest_lock(digest, db_engine=db.get_bind()):
                # The initial candidate query may be stale. Refresh every
                # decision after taking the shared writer/collector lock.
                db.expire_all()
                asset_refs = db.query(Asset.id).filter(Asset.sha256 == digest).limit(1).all()
                revision_refs = (
                    db.query(RevisionAsset.id)
                    .filter(RevisionAsset.sha256 == digest)
                    .limit(1)
                    .all()
                )
                if asset_refs or revision_refs:
                    report.append({"sha256": digest, "status": "referenced"})
                    continue

                intents = (
                    db.query(BlobUploadIntent)
                    .filter(BlobUploadIntent.sha256 == digest)
                    .all()
                )
                active = [
                    intent for intent in intents
                    if intent.state in {"pending", "stored"} and intent.expires_at > current
                ]
                if active:
                    report.append({"sha256": digest, "status": "active_intent"})
                    continue

                recent = [
                    intent for intent in intents
                    if intent.created_at > cutoff or intent.updated_at > cutoff
                ]
                if recent:
                    report.append({"sha256": digest, "status": "inside_grace_period"})
                    continue

                eligible = [
                    intent for intent in intents
                    if (
                        intent.state in {"failed", "committed"}
                        or (
                            intent.state in {"pending", "stored"}
                            and intent.expires_at <= current
                        )
                    )
                    and intent.updated_at <= cutoff
                    and intent.created_at <= cutoff
                ]
                if not eligible:
                    report.append({"sha256": digest, "status": "no_eligible_intent"})
                    continue

                try:
                    payload = storage.get_bytes(digest)
                except Exception as exc:
                    report.append({
                        "sha256": digest,
                        "status": "storage_verification_error",
                        "error_type": type(exc).__name__,
                    })
                    continue
                if payload is None:
                    report.append({"sha256": digest, "status": "object_missing"})
                    continue
                actual_digest = hashlib.sha256(payload).hexdigest()
                if actual_digest != digest:
                    report.append({
                        "sha256": digest,
                        "status": "content_hash_mismatch",
                        "actual_sha256": actual_digest,
                        "size_bytes": len(payload),
                    })
                    continue

                # This is a candidate for human review only. The function
                # deliberately exposes no deletion flag or storage delete call.
                report.append({
                    "sha256": digest,
                    "status": "orphan_candidate",
                    "size_bytes": len(payload),
                    "intent_count": len(intents),
                    "grace_period_seconds": int(grace_period.total_seconds()),
                })
        except Exception as exc:
            db.rollback()
            report.append({
                "sha256": digest,
                "status": "lock_or_database_error",
                "error_type": type(exc).__name__,
            })
    return report
