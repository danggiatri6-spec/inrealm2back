"""Gateway credentials and region bindings."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import GatewayCredential, RegionBinding, RezzerScenePreset, Scene
from ..schemas import BindingCreate, BindingOut, BindingUpdate, GatewayCreate, GatewayOut, GatewayStatusListOut, GatewayStatusOut, RezzerPresetCreate, RezzerPresetOut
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
        placement_mode=body.placement_mode,
        offset_x=body.offset[0],
        offset_y=body.offset[1],
        offset_z=body.offset[2],
        rotation_yaw_deg=body.rotation_yaw_deg,
        elevation_mode=body.elevation_mode,
        fixed_altitude_m=body.fixed_altitude_m,
        hide_outside_parcel=body.hide_outside_parcel,
        enabled=body.enabled,
    )
    db.add(binding)
    db.commit()
    db.refresh(binding)
    return _binding_out(binding)


def _binding_out(b: RegionBinding) -> BindingOut:
    return BindingOut(
        id=b.id,
        gateway_id=b.gateway_id,
        scene_id=b.scene_id,
        region_name=b.region_name,
        region_corner=b.region_corner,
        parcel_id=b.parcel_id,
        anchor_x=b.anchor_x,
        anchor_y=b.anchor_y,
        anchor_z=b.anchor_z,
        placement_mode=b.placement_mode or "parcel_center",
        offset=[b.offset_x or 0.0, b.offset_y or 0.0, b.offset_z or 0.0],
        rotation_yaw_deg=b.rotation_yaw_deg or 0.0,
        elevation_mode=b.elevation_mode or "parcel_ground",
        fixed_altitude_m=b.fixed_altitude_m,
        hide_outside_parcel=b.hide_outside_parcel,
        enabled=b.enabled,
        active_rezzer_scene=b.active_rezzer_scene or "",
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
    return [_binding_out(b) for b in rows]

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
    if body.placement_mode is not None:
        row.placement_mode = body.placement_mode
    if body.offset is not None:
        row.offset_x, row.offset_y, row.offset_z = body.offset[0], body.offset[1], body.offset[2]
    if body.rotation_yaw_deg is not None:
        row.rotation_yaw_deg = body.rotation_yaw_deg
    if body.elevation_mode is not None:
        row.elevation_mode = body.elevation_mode
    if body.fixed_altitude_m is not None:
        row.fixed_altitude_m = body.fixed_altitude_m
    next_elevation = row.elevation_mode or "parcel_ground"
    if next_elevation == "fixed_altitude" and row.fixed_altitude_m is None:
        if (row.placement_mode or "parcel_center") == "manual_anchor":
            row.fixed_altitude_m = row.anchor_z
        else:
            raise HTTPException(
                status_code=422,
                detail="fixed_altitude_m is required when elevation_mode is fixed_altitude",
            )
    if body.hide_outside_parcel is not None:
        row.hide_outside_parcel = body.hide_outside_parcel
    if body.enabled is not None:
        row.enabled = body.enabled
    db.commit()
    db.refresh(row)
    return _binding_out(row)


class OwnerRezSceneRequest(BaseModel):
    scene_id: str = Field(min_length=1, max_length=128)
    region_name: str = Field(min_length=1, max_length=128)
    parcel_id: str = Field(default="", max_length=128)
    avatar_name: str = Field(default="", max_length=128)
    anchor_x: float = 0.0
    anchor_y: float = 0.0
    anchor_z: float = 0.0


@router.post("/bindings/rez-scene")
def owner_rez_scene_auto_unbind(
    body: OwnerRezSceneRequest,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> dict:
    """One-click Rez Scene for the Owner Console: no manual gateway token required, auto-unbinds previous parcel."""
    scene = db.query(Scene).filter(Scene.id == body.scene_id, Scene.owner_id == owner_id).one_or_none()
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")

    gateway = (
        db.query(GatewayCredential)
        .filter(GatewayCredential.owner_id == owner_id, GatewayCredential.revoked.is_(False))
        .order_by(GatewayCredential.created_at.asc())
        .first()
    )
    if gateway is None:
        gw_id = new_opaque_id("gw_")
        label = f"Auto ({body.avatar_name.strip()})" if body.avatar_name.strip() else "Auto Rezzer"
        gateway = GatewayCredential(
            id=gw_id,
            owner_id=owner_id,
            token_hash=hash_token(new_opaque_id("gtk_", 24)),
            label=label,
            revoked=False,
        )
        db.add(gateway)
        db.flush()

    target_region = body.region_name.strip()
    target_parcel = body.parcel_id.strip()

    existing_rows = db.query(RegionBinding).filter(RegionBinding.scene_id == scene.id).all()
    unbound: list[dict] = []
    target_row: RegionBinding | None = None
    for row in existing_rows:
        same_target = (
            (row.region_name or "").strip().lower() == target_region.lower()
            and (row.parcel_id or "").strip().lower() == target_parcel.lower()
        )
        if same_target:
            target_row = row
        elif row.enabled:
            row.enabled = False
            unbound.append({"id": row.id, "region_name": row.region_name, "parcel_id": row.parcel_id})

    if target_row is None:
        target_row = RegionBinding(
            gateway_id=gateway.id,
            scene_id=scene.id,
            region_name=target_region,
            region_corner="",
            parcel_id=target_parcel,
            anchor_x=body.anchor_x,
            anchor_y=body.anchor_y,
            anchor_z=body.anchor_z,
            placement_mode="parcel_center",
            elevation_mode="parcel_ground",
            hide_outside_parcel=True,
            enabled=True,
        )
        db.add(target_row)
    else:
        target_row.gateway_id = gateway.id
        target_row.anchor_x = body.anchor_x
        target_row.anchor_y = body.anchor_y
        target_row.anchor_z = body.anchor_z
        target_row.enabled = True

    db.commit()
    db.refresh(target_row)
    return {
        "scene_id": scene.id,
        "scene_title": scene.title,
        "avatar_name": body.avatar_name.strip(),
        "binding": _binding_out(target_row).model_dump(),
        "unbound_bindings": unbound,
    }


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



def _build_preset_out(db: Session, preset: RezzerScenePreset, binding: RegionBinding) -> RezzerPresetOut:
    scene = db.query(Scene).filter(Scene.id == preset.inrealm_scene_id).one_or_none()
    is_active = (
        binding.scene_id == preset.inrealm_scene_id
        and (binding.active_rezzer_scene or "").strip().casefold() == preset.rezzer_scene_name.strip().casefold()
    )
    return RezzerPresetOut(
        id=preset.id,
        binding_id=preset.binding_id,
        region_name=binding.region_name,
        rezzer_scene_name=preset.rezzer_scene_name,
        inrealm_scene_id=preset.inrealm_scene_id,
        inrealm_scene_title=scene.title if scene else preset.inrealm_scene_id,
        label=preset.label,
        is_active=is_active,
        created_at=preset.created_at,
    )


@router.get("/rezzer-presets", response_model=list[RezzerPresetOut])
def list_rezzer_presets(
    owner_id: Annotated[str, Depends(require_owner)],
    binding_id: int | None = None,
    db: Session = Depends(get_db),
) -> list[RezzerPresetOut]:
    q = db.query(RezzerScenePreset).filter(RezzerScenePreset.owner_id == owner_id)
    if binding_id is not None:
        q = q.filter(RezzerScenePreset.binding_id == binding_id)
    rows = q.order_by(RezzerScenePreset.binding_id.asc(), RezzerScenePreset.id.asc()).all()
    result: list[RezzerPresetOut] = []
    for p in rows:
        b = db.query(RegionBinding).filter(RegionBinding.id == p.binding_id).one_or_none()
        if b:
            result.append(_build_preset_out(db, p, b))
    return result


@router.post("/rezzer-presets", response_model=RezzerPresetOut, status_code=201)
def upsert_rezzer_preset(
    body: RezzerPresetCreate,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> RezzerPresetOut:
    binding = (
        db.query(RegionBinding)
        .join(GatewayCredential)
        .filter(RegionBinding.id == body.binding_id, GatewayCredential.owner_id == owner_id)
        .one_or_none()
    )
    if binding is None:
        raise HTTPException(status_code=404, detail="Binding not found")
    scene = db.query(Scene).filter(Scene.id == body.inrealm_scene_id, Scene.owner_id == owner_id).one_or_none()
    if scene is None:
        raise HTTPException(status_code=404, detail="InRealm scene not found")

    clean_name = body.rezzer_scene_name.strip()
    existing = (
        db.query(RezzerScenePreset)
        .filter(
            RezzerScenePreset.binding_id == binding.id,
            RezzerScenePreset.rezzer_scene_name == clean_name,
        )
        .one_or_none()
    )
    if existing:
        existing.inrealm_scene_id = scene.id
        existing.label = body.label.strip()
        preset = existing
    else:
        preset = RezzerScenePreset(
            owner_id=owner_id,
            binding_id=binding.id,
            rezzer_scene_name=clean_name,
            inrealm_scene_id=scene.id,
            label=body.label.strip(),
        )
        db.add(preset)

    db.commit()
    db.refresh(preset)
    return _build_preset_out(db, preset, binding)


@router.post("/rezzer-presets/{preset_id}/activate", response_model=RezzerPresetOut)
def activate_rezzer_preset(
    preset_id: int,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> RezzerPresetOut:
    preset = (
        db.query(RezzerScenePreset)
        .filter(RezzerScenePreset.id == preset_id, RezzerScenePreset.owner_id == owner_id)
        .one_or_none()
    )
    if preset is None:
        raise HTTPException(status_code=404, detail="Rezzer preset not found")
    binding = (
        db.query(RegionBinding)
        .join(GatewayCredential)
        .filter(RegionBinding.id == preset.binding_id, GatewayCredential.owner_id == owner_id)
        .one_or_none()
    )
    if binding is None:
        raise HTTPException(status_code=404, detail="Binding not found")

    binding.scene_id = preset.inrealm_scene_id
    binding.active_rezzer_scene = preset.rezzer_scene_name
    db.commit()
    db.refresh(binding)
    return _build_preset_out(db, preset, binding)


@router.delete("/rezzer-presets/{preset_id}", status_code=204, response_class=Response)
def delete_rezzer_preset(
    preset_id: int,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> Response:
    preset = (
        db.query(RezzerScenePreset)
        .filter(RezzerScenePreset.id == preset_id, RezzerScenePreset.owner_id == owner_id)
        .one_or_none()
    )
    if preset is None:
        raise HTTPException(status_code=404, detail="Rezzer preset not found")
    db.delete(preset)
    db.commit()
    return Response(status_code=204)
