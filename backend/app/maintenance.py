"""Bounded cleanup for expired bearer credentials and visitor identifiers."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.orm import Session

from .models import AssetGrant, PreviewTicket


def prune_expired_ephemeral_records(
    db: Session,
    *,
    now: datetime | None = None,
) -> dict[str, int]:
    """Delete expired preview tickets and asset grants; never delete scene assets."""
    cutoff = now or datetime.now(timezone.utc)
    if cutoff.tzinfo is None:
        cutoff = cutoff.replace(tzinfo=timezone.utc)

    tickets_deleted = (
        db.query(PreviewTicket)
        .filter(PreviewTicket.expires_at <= cutoff)
        .delete(synchronize_session=False)
    )
    grants_deleted = (
        db.query(AssetGrant)
        .filter(AssetGrant.expires_at <= cutoff)
        .delete(synchronize_session=False)
    )
    db.commit()
    return {
        "preview_tickets_deleted": int(tickets_deleted),
        "asset_grants_deleted": int(grants_deleted),
    }
