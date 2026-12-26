"""Public preview bootstrap and asset delivery grants."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy import exists, or_, select, update
from sqlalchemy.orm import Session

from .. import storage
from ..config import ASSET_GRANT_TTL, PUBLIC_BASE_URL
from ..database import get_db
from ..models import AssetGrant, GatewayCredential, PreviewTicket, RegionBinding, RevisionAsset, Scene, SceneRevision
from ..schemas import AssetGrantOut, PreviewBootstrap
from ..security import hash_token, new_opaque_id

router = APIRouter(tags=["preview"])


def _resolve_ticket(raw_ticket: str, db: Session) -> PreviewTicket:
    ticket = (
        db.query(PreviewTicket)
        .filter(PreviewTicket.ticket_hash == hash_token(raw_ticket))
        .one_or_none()
    )
    if not ticket:
        raise HTTPException(status_code=404, detail="Invalid or expired ticket")
    now = datetime.now(timezone.utc)
    exp = ticket.expires_at
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    if exp <= now or ticket.redeemed:
        raise HTTPException(status_code=404, detail="Invalid or expired ticket")
    return ticket


@router.get("/api/v1/preview/{ticket}", response_model=PreviewBootstrap)
def preview_bootstrap(ticket: str, db: Session = Depends(get_db)) -> PreviewBootstrap:
    pt = _resolve_ticket(ticket, db)
    gateway = db.query(GatewayCredential).filter(
        GatewayCredential.id == pt.gateway_id, GatewayCredential.revoked.is_(False)
    ).with_for_update(read=True).one_or_none()
    if not gateway:
        raise HTTPException(status_code=404, detail="Invalid or expired ticket")
    scene = db.query(Scene).filter(Scene.id == pt.scene_id).one_or_none()
    if not scene:
        raise HTTPException(status_code=404, detail="Scene not found")
    # A ticket is only a short-lived handoff, not a permanent share grant.
    # Re-check current publication and visibility when it is redeemed so an
    # owner can immediately withdraw visitor access by unpublishing or making
    # the Scene private.
    if scene.status != "published" or scene.visibility not in {"unlisted", "public"}:
        raise HTTPException(status_code=404, detail="Scene is not available for visitor preview")
    rev = (
        db.query(SceneRevision)
        .filter(
            SceneRevision.scene_id == pt.scene_id,
            SceneRevision.revision_number == pt.revision_number,
        )
        .one_or_none()
    )
    if not rev:
        raise HTTPException(status_code=404, detail="Revision not found")

    links = db.query(RevisionAsset).filter(RevisionAsset.revision_id == rev.id).all()
    assets: list[AssetGrantOut] = []
    for link in links:
        raw_grant = new_opaque_id("gr_", 20)
        db.add(
            AssetGrant(
                id=new_opaque_id("ag_"),
                grant_hash=hash_token(raw_grant),
                scene_id=pt.scene_id,
                revision_number=pt.revision_number,
                asset_path=link.asset_path,
                sha256=link.sha256,
                gateway_id=pt.gateway_id,
                expires_at=datetime.now(timezone.utc) + timedelta(seconds=ASSET_GRANT_TTL),
            )
        )
        assets.append(
            AssetGrantOut(
                path=link.asset_path,
                sha256=link.sha256,
                url=f"{PUBLIC_BASE_URL}/api/v1/delivery/assets/{raw_grant}",
                media_type=link.media_type,
            )
        )

    # Atomically claim the ticket. Concurrent requests can only redeem it once.
    claimed = db.execute(
        update(PreviewTicket)
        .where(
            PreviewTicket.id == pt.id,
            PreviewTicket.redeemed.is_(False),
            PreviewTicket.expires_at > datetime.now(timezone.utc),
            exists(
                select(GatewayCredential.id).where(
                    GatewayCredential.id == PreviewTicket.gateway_id,
                    GatewayCredential.revoked.is_(False),
                )
            ),
        )
        .values(redeemed=True)
        # The expiry predicate compares aware UTC values in SQL. Disable ORM
        # in-memory evaluation because SQLite may return naive datetimes.
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        db.rollback()
        raise HTTPException(status_code=404, detail="Invalid or expired ticket")

    db.commit()
    return PreviewBootstrap(
        scene_id=scene.id,
        revision_number=pt.revision_number,
        title=scene.title,
        manifest=json.loads(rev.manifest_json),
        assets=assets,
    )


@router.get("/api/v1/delivery/assets/{grant}")
def deliver_asset(grant: str, db: Session = Depends(get_db)) -> Response:
    row = db.query(AssetGrant).filter(AssetGrant.grant_hash == hash_token(grant)).one_or_none()
    if not row:
        raise HTTPException(status_code=404, detail="Invalid grant")
    gateway = db.query(GatewayCredential).filter(
        GatewayCredential.id == row.gateway_id, GatewayCredential.revoked.is_(False)
    ).with_for_update(read=True).one_or_none()
    if not gateway:
        raise HTTPException(status_code=404, detail="Invalid or revoked asset grant")
    now = datetime.now(timezone.utc)
    exp = row.expires_at
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    if exp <= now:
        raise HTTPException(status_code=404, detail="Grant expired")
    # A grant is valid only while its exact immutable revision/path/digest
    # reference still exists. Do not serve an orphaned or scope-mismatched grant.
    link = (
        db.query(RevisionAsset)
        .join(SceneRevision)
        .join(Scene, Scene.id == SceneRevision.scene_id)
        .filter(
            SceneRevision.scene_id == row.scene_id,
            SceneRevision.revision_number == row.revision_number,
            Scene.status == "published",
            or_(
                Scene.visibility.in_({"unlisted", "public"}),
                exists().where(RegionBinding.scene_id == Scene.id, RegionBinding.enabled.is_(True)),
            ),
            RevisionAsset.asset_path == row.asset_path,
            RevisionAsset.sha256 == row.sha256,
        )
        .first()
    )
    if not link:
        raise HTTPException(status_code=404, detail="Asset grant scope not found")

    data = storage.get_bytes(row.sha256)
    if data is None:
        raise HTTPException(status_code=404, detail="Asset missing")

    media = link.media_type or "application/octet-stream"

    return Response(
        content=data,
        media_type=media,
        headers={
            "Cache-Control": "private, no-store",
            "X-Asset-Path": row.asset_path,
            "X-Asset-SHA256": row.sha256,
            "X-Content-Type-Options": "nosniff",
        },
    )
