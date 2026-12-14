"""Gateway credentials and region bindings."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import GatewayCredential, RegionBinding, Scene
from ..schemas import BindingCreate, BindingOut, BindingUpdate, GatewayCreate, GatewayOut, GatewayStatusListOut, GatewayStatusOut
from ..security import hash_token, new_opaque_id, require_owner

router = APIRouter(prefix="/api/v1", tags=["gateways"])


@router.post("/gateways", response_model=GatewayOut, status_code=201)
def create_gateway(
    body: GatewayCreate,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> GatewayOut:
    gateway_id = new_opaque_id("gw_")
    raw_token = new_opaque_id("gtk_", 24)
    row = GatewayCredential(
        id=gateway_id,
        owner_id=owner_id,
        token_hash=hash_token(raw_token),
        label=body.label or "",
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return GatewayOut(
        id=row.id,
        label=row.label,
        token=raw_token,  # one-time reveal
        revoked=row.revoked,
        created_at=row.created_at,
    )


@router.get("/gateways", response_model=list[GatewayOut])
def list_gateways(
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> list[GatewayOut]:
    rows = db.query(GatewayCredential).filter(GatewayCredential.owner_id == owner_id).all()
    return [
        GatewayOut(id=r.id, label=r.label, token=None, revoked=r.revoked, created_at=r.created_at)
        for r in rows
    ]


@router.get("/gateways/status", response_model=GatewayStatusListOut)
def get_gateways_status(
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
    threshold_seconds: int = Query(default=15, ge=3, le=300),
) -> GatewayStatusListOut:
    now_utc = datetime.now(timezone.utc)
    rows = (
        db.query(GatewayCredential)
        .filter(GatewayCredential.owner_id == owner_id)
        .order_by(GatewayCredential.created_at.desc())
        .all()
    )
    items: list[GatewayStatusOut] = []
    for r in rows:
        seconds_since: int | None = None
        is_online = False
        if r.last_seen_at is not None and not r.revoked:
            seen_at = (
                r.last_seen_at.replace(tzinfo=timezone.utc)
                if r.last_seen_at.tzinfo is None
                else r.last_seen_at
            )
            seconds_since = max(0, int((now_utc - seen_at).total_seconds()))
            is_online = seconds_since <= threshold_seconds
        items.append(
            GatewayStatusOut(
                gateway_id=r.id,
                label=r.label,
                revoked=r.revoked,
                online=is_online,
                seconds_since_seen=seconds_since,
                last_seen_at=r.last_seen_at,
                last_region_name=r.last_region_name,
                last_region_corner=r.last_region_corner,
                last_binding_id=r.last_binding_id,
                last_layer_count=r.last_layer_count or 0,
            )
        )
    return GatewayStatusListOut(
        online_threshold_seconds=threshold_seconds,
        items=items,
    )


@router.post("/gateways/{gateway_id}/revoke", response_model=GatewayOut)
def revoke_gateway(
    gateway_id: str,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> GatewayOut:
    row = (
        db.query(GatewayCredential)
        .filter(GatewayCredential.id == gateway_id, GatewayCredential.owner_id == owner_id)
        .one_or_none()
    )
    if not row:
        raise HTTPException(status_code=404, detail="Gateway not found")
    row.revoked = True
    row.rotated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(row)
    return GatewayOut(id=row.id, label=row.label, token=None, revoked=row.revoked, created_at=row.created_at)




@router.post("/gateways/{gateway_id}/rotate", response_model=GatewayOut)
def rotate_gateway(
    gateway_id: str,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> GatewayOut:
    """Rotate gateway credential in-place: old token stops working immediately, bindings stay intact."""
    row = (
        db.query(GatewayCredential)
        .filter(GatewayCredential.id == gateway_id, GatewayCredential.owner_id == owner_id)
        .one_or_none()
    )
    if not row or row.revoked:
        raise HTTPException(status_code=404, detail="Gateway not found or revoked")
    raw_token = new_opaque_id("gtk_", 24)
    row.token_hash = hash_token(raw_token)
    row.rotated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(row)
    return GatewayOut(
        id=row.id,
        label=row.label,
        token=raw_token,  # one-time reveal
        revoked=row.revoked,
        created_at=row.created_at,
    )


@router.post("/bindings", response_model=BindingOut, status_code=201)
def create_binding(
    body: BindingCreate,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> BindingOut:
    gw = (
        db.query(GatewayCredential)
        .filter(GatewayCredential.id == body.gateway_id, GatewayCredential.owner_id == owner_id)
        .one_or_none()
    )
    if not gw or gw.revoked:
        raise HTTPException(status_code=404, detail="Gateway not found or revoked")
    scene = db.query(Scene).filter(Scene.id == body.scene_id, Scene.owner_id == owner_id).one_or_none()
    if not scene:
        raise HTTPException(status_code=404, detail="Scene not found")
    binding = RegionBinding(
        gateway_id=body.gateway_id,
        scene_id=body.scene_id,
        region_name=body.region_name,
        region_corner=body.region_corner,
        parcel_id=body.parcel_id,
        anchor_x=body.anchor_x,
        anchor_y=body.anchor_y,
        anchor_z=body.anchor_z,
        layer_radius_z=body.layer_radius_z,
        audio_stream_url=body.audio_stream_url.strip(),
        hide_outside_parcel=body.hide_outside_parcel,
        ocean_enabled=(body.ground_type.strip().lower() == "ocean") and body.ocean_enabled,
        ground_type=(body.ground_type.strip().lower() or ("ocean" if body.ocean_enabled else "none")),
        enabled=body.enabled,
    )
    db.add(binding)
    db.commit()
    db.refresh(binding)
    return BindingOut(
        id=binding.id,
        gateway_id=binding.gateway_id,
        scene_id=binding.scene_id,
        region_name=binding.region_name,
        region_corner=binding.region_corner,
        parcel_id=binding.parcel_id,
        anchor_x=binding.anchor_x,
        anchor_y=binding.anchor_y,
        anchor_z=binding.anchor_z,
        layer_radius_z=binding.layer_radius_z,
        audio_stream_url=binding.audio_stream_url or "",
        hide_outside_parcel=binding.hide_outside_parcel,
        ocean_enabled=bool(getattr(binding, "ocean_enabled", True)),
        ground_type=(getattr(binding, "ground_type", None) or ("ocean" if getattr(binding, "ocean_enabled", True) else "none")),
        enabled=binding.enabled,
    )


@router.get("/bindings", response_model=list[BindingOut])
def list_bindings(
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> list[BindingOut]:
    rows = (
        db.query(RegionBinding)
        .join(GatewayCredential)
        .filter(GatewayCredential.owner_id == owner_id)
        .all()
    )
    return [
        BindingOut(
            id=b.id,
            gateway_id=b.gateway_id,
            scene_id=b.scene_id,
            region_name=b.region_name,
            region_corner=b.region_corner,
            parcel_id=b.parcel_id,
            anchor_x=b.anchor_x,
            anchor_y=b.anchor_y,
            anchor_z=b.anchor_z,
            layer_radius_z=b.layer_radius_z,
            audio_stream_url=b.audio_stream_url or "",
            hide_outside_parcel=b.hide_outside_parcel,
            ocean_enabled=bool(getattr(b, "ocean_enabled", True)),
            ground_type=(getattr(b, "ground_type", None) or ("ocean" if getattr(b, "ocean_enabled", True) else "none")),
            enabled=b.enabled,
        )
        for b in rows
    ]

@router.patch("/bindings/{binding_id}", response_model=BindingOut)
def update_binding(
    binding_id: int,
    body: BindingUpdate,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> BindingOut:
    row = (
        db.query(RegionBinding)
        .join(GatewayCredential)
        .filter(
            RegionBinding.id == binding_id,
            GatewayCredential.owner_id == owner_id,
        )
        .one_or_none()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Binding not found")
    if body.region_name is not None:
        row.region_name = body.region_name
    if body.region_corner is not None:
        row.region_corner = body.region_corner
    if body.parcel_id is not None:
        row.parcel_id = body.parcel_id
    if body.anchor_x is not None:
        row.anchor_x = body.anchor_x
    if body.anchor_y is not None:
        row.anchor_y = body.anchor_y
    if body.anchor_z is not None:
        row.anchor_z = body.anchor_z
    if body.layer_radius_z is not None:
        row.layer_radius_z = body.layer_radius_z
    if body.audio_stream_url is not None:
        row.audio_stream_url = body.audio_stream_url.strip()
    if body.hide_outside_parcel is not None:
        row.hide_outside_parcel = body.hide_outside_parcel
    if body.ground_type is not None:
        gt = body.ground_type.strip().lower() or "ocean"
        row.ground_type = gt
        row.ocean_enabled = (gt == "ocean")
    elif body.ocean_enabled is not None:
        row.ocean_enabled = body.ocean_enabled
        row.ground_type = "ocean" if body.ocean_enabled else "none"
    if body.enabled is not None:
        row.enabled = body.enabled
    db.commit()
    db.refresh(row)
    return BindingOut(
        id=row.id,
        gateway_id=row.gateway_id,
        scene_id=row.scene_id,
        region_name=row.region_name,
        region_corner=row.region_corner,
        parcel_id=row.parcel_id,
        anchor_x=row.anchor_x,
        anchor_y=row.anchor_y,
        anchor_z=row.anchor_z,
        layer_radius_z=row.layer_radius_z,
        audio_stream_url=row.audio_stream_url or "",
        hide_outside_parcel=row.hide_outside_parcel,
        ocean_enabled=bool(getattr(row, "ocean_enabled", True)),
        ground_type=(getattr(row, "ground_type", None) or ("ocean" if getattr(row, "ocean_enabled", True) else "none")),
        enabled=row.enabled,
    )


@router.delete("/bindings/{binding_id}", status_code=204, response_class=Response)
def delete_binding(
    binding_id: int,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> Response:
    row = (
        db.query(RegionBinding)
        .join(GatewayCredential)
        .filter(
            RegionBinding.id == binding_id,
            GatewayCredential.owner_id == owner_id,
        )
        .one_or_none()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Binding not found")
    db.delete(row)
    db.commit()
    return Response(status_code=204)
