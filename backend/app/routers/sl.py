"""Second Life region presence handoff."""
from __future__ import annotations

import json

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..config import (
    PREVIEW_TICKET_TTL,
    PUBLIC_VIEWER_BASE_URL,
    REGION_PRESENCE_AVATAR_RATE_PER_MINUTE,
    REGION_PRESENCE_RATE_PER_MINUTE,
)
from ..database import get_db
from ..models import GatewayCredential, PreviewTicket, RegionBinding, RezzerScenePreset, Scene, SceneRevision
from ..schemas import RegionPresenceRequest, RegionPresenceResponse, RezzerSyncRequest, RezzerSyncResponse
from ..security import hash_token, new_opaque_id, resolve_gateway
from ..services.rate_limit import check_rate_scopes

router = APIRouter(prefix="/api/v1/sl", tags=["secondlife"])
public_router = APIRouter(prefix="/api/v1/public", tags=["public"])


def _normalize_region_corner(value: str) -> tuple[float, float] | str:
    raw = value.strip()
    if not raw:
        return ""
    try:
        parts = [p.strip() for p in raw.strip("<>()[]").split(",") if p.strip() != ""]
        if len(parts) not in (2, 3):
            return raw.casefold()
        return (round(float(parts[0]), 3), round(float(parts[1]), 3))
    except ValueError:
        return raw.casefold()


def _select_region_binding(
    db: Session,
    gateway_id: str,
    region_name: str,
    region_corner: str,
) -> RegionBinding | None:
    candidates = (
        db.query(RegionBinding)
        .filter(
            RegionBinding.gateway_id == gateway_id,
            RegionBinding.enabled.is_(True),
        )
        .order_by(RegionBinding.id.desc())
        .all()
    )
    requested_corner = _normalize_region_corner(region_corner)
    matches: list[tuple[int, int, RegionBinding]] = []
    for candidate in candidates:
        candidate_name = candidate.region_name.strip()
        candidate_corner = candidate.region_corner.strip()
        if candidate_name and candidate_name.casefold() != region_name.strip().casefold():
            continue
        if candidate_corner and _normalize_region_corner(candidate_corner) != requested_corner:
            continue
        specificity = int(bool(candidate_name)) + int(bool(candidate_corner))
        matches.append((specificity, candidate.id, candidate))
    if not matches:
        return None
    return max(matches, key=lambda item: (item[0], item[1]))[2]


@router.post("/region-presence", response_model=RegionPresenceResponse)
def region_presence(
    body: RegionPresenceRequest,
    gateway: GatewayCredential = Depends(resolve_gateway),
    db: Session = Depends(get_db),
) -> RegionPresenceResponse:
    # The gateway cap protects the service; the per-avatar cap prevents one
    # client from exhausting the aggregate allowance. Hash untrusted avatar IDs.
    import hashlib

    avatar_scope = hashlib.sha256(body.avatar_id.encode("utf-8")).hexdigest()
    check_rate_scopes(
        [
            (f"presence:{{{gateway.id}}}:gateway", REGION_PRESENCE_RATE_PER_MINUTE),
            (
                f"presence:{{{gateway.id}}}:avatar:{avatar_scope}",
                REGION_PRESENCE_AVATAR_RATE_PER_MINUTE,
            ),
        ]
    )

    binding = _select_region_binding(
        db,
        gateway.id,
        body.region_name,
        body.region_corner,
    )
    if not binding:
        raise HTTPException(status_code=404, detail="No published Scene mapping for this gateway")

    scene = db.query(Scene).filter(Scene.id == binding.scene_id).one_or_none()
    if not scene:
        raise HTTPException(status_code=404, detail="Bound Scene is not published")
    # Enforce tenant ownership again at the trust boundary; do not rely only on
    # the owner-scoped binding creation endpoint or imported database state.
    if scene.owner_id != gateway.owner_id:
        raise HTTPException(status_code=404, detail="No published Scene mapping for this gateway")
    if scene.status != "published":
        raise HTTPException(status_code=404, detail="Bound Scene is not published")
    # A published Scene is not automatically shareable: private visibility
    # must remain private even when a region binding exists.
    if scene.visibility not in {"unlisted", "public"}:
        raise HTTPException(status_code=404, detail="No published Scene mapping for this gateway")
    if scene.current_revision < 1:
        raise HTTPException(status_code=404, detail="Bound Scene has no revision")

    rev = (
        db.query(SceneRevision)
        .filter(
            SceneRevision.scene_id == scene.id,
            SceneRevision.revision_number == scene.current_revision,
        )
        .one_or_none()
    )
    if not rev:
        raise HTTPException(status_code=404, detail="Scene revision missing")

    raw_ticket = new_opaque_id("tkt_", 24)
    ticket = PreviewTicket(
        id=new_opaque_id("pt_"),
        ticket_hash=hash_token(raw_ticket),
        scene_id=scene.id,
        revision_number=scene.current_revision,
        avatar_id=avatar_scope,  # retain only a one-way hash of the external SL identifier
        gateway_id=gateway.id,
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=PREVIEW_TICKET_TTL),
    )
    db.add(ticket)
    db.commit()

    url = f"{PUBLIC_VIEWER_BASE_URL}/preview/{raw_ticket}"
    return RegionPresenceResponse(avatar_id=body.avatar_id, url=url)

@router.get("/region-scenes")
def list_region_scenes(
    region_name: str = "",
    region_corner: str = "",
    gateway: GatewayCredential = Depends(resolve_gateway),
    db: Session = Depends(get_db),
):
    """Return all enabled, published InRealm Mode layers (Terrain + Water + Parcel Isolation rules) for this Region."""
    from ..config import ASSET_GRANT_TTL, PUBLIC_BASE_URL
    from ..models import AssetGrant, RevisionAsset
    from ..schemas import AssetGrantOut, RegionSceneLayerOut

    candidates = (
        db.query(RegionBinding)
        .filter(
            RegionBinding.gateway_id == gateway.id,
            RegionBinding.enabled.is_(True),
        )
        .order_by(RegionBinding.id.asc())
        .all()
    )
    requested_corner = _normalize_region_corner(region_corner)
    layers: list[RegionSceneLayerOut] = []

    for b in candidates:
        b_name = b.region_name.strip()
        b_corner = b.region_corner.strip()
        if region_name.strip() and b_name and b_name.casefold() != region_name.strip().casefold():
            continue
        if region_corner.strip() and b_corner and _normalize_region_corner(b_corner) != requested_corner:
            continue

        scene = db.query(Scene).filter(Scene.id == b.scene_id).one_or_none()
        if not scene or scene.owner_id != gateway.owner_id:
            continue
        if scene.status != "published" or scene.visibility not in {"unlisted", "public"}:
            continue
        if scene.current_revision < 1:
            continue

        rev = (
            db.query(SceneRevision)
            .filter(
                SceneRevision.scene_id == scene.id,
                SceneRevision.revision_number == scene.current_revision,
            )
            .one_or_none()
        )
        if not rev:
            continue

        links = db.query(RevisionAsset).filter(RevisionAsset.revision_id == rev.id).all()
        assets: list[AssetGrantOut] = []
        for link in links:
            raw_grant = new_opaque_id("gr_", 20)
            db.add(
                AssetGrant(
                    id=new_opaque_id("ag_"),
                    grant_hash=hash_token(raw_grant),
                    scene_id=scene.id,
                    revision_number=scene.current_revision,
                    asset_path=link.asset_path,
                    sha256=link.sha256,
                    gateway_id=gateway.id,
                    expires_at=datetime.now(timezone.utc) + timedelta(seconds=ASSET_GRANT_TTL * 3),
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

        manifest_data = json.loads(rev.manifest_json)
        ground_type = str(manifest_data.get("ground_type") or "ocean")
        ocean_enabled = bool(manifest_data.get("ocean_enabled", ground_type == "ocean"))
        env_settings = manifest_data.get("env_settings") if isinstance(manifest_data.get("env_settings"), dict) else {}

        layers.append(
            RegionSceneLayerOut(
                binding_id=b.id,
                scene_id=scene.id,
                title=scene.title,
                revision_number=scene.current_revision,
                parcel_id=b.parcel_id,
                anchor_position=[b.anchor_x, b.anchor_y, b.anchor_z],
                placement_mode=b.placement_mode or "parcel_center",
                offset=[b.offset_x or 0.0, b.offset_y or 0.0, b.offset_z or 0.0],
                rotation_yaw_deg=b.rotation_yaw_deg or 0.0,
                elevation_mode=b.elevation_mode or "parcel_ground",
                fixed_altitude_m=b.fixed_altitude_m,
                audio_stream_url=(manifest_data.get("audio_stream_url") or ""),
                hide_outside_parcel=b.hide_outside_parcel,
                ground_type=ground_type,
                ocean_enabled=ocean_enabled,
                env_settings=env_settings,
                manifest=manifest_data,
                assets=assets,
            )
        )

    gateway.last_seen_at = datetime.now(timezone.utc)
    gateway.last_region_name = region_name.strip() or None
    gateway.last_region_corner = region_corner.strip() or None
    gateway.last_binding_id = layers[0].binding_id if layers else None
    gateway.last_layer_count = len(layers)
    db.add(gateway)
    db.commit()
    return {"region_name": region_name, "layers": layers}


@public_router.get("/region-scenes")
def list_public_region_scenes(
    region_name: str = "",
    region_corner: str = "",
    db: Session = Depends(get_db),
):
    """Return enabled, published, public InRealm Mode layers for a Region without requiring a gateway token."""
    from ..config import ASSET_GRANT_TTL, PUBLIC_BASE_URL
    from ..models import AssetGrant, RevisionAsset
    from ..schemas import AssetGrantOut, RegionSceneLayerOut

    candidates = (
        db.query(RegionBinding)
        .filter(RegionBinding.enabled.is_(True))
        .order_by(RegionBinding.id.asc())
        .all()
    )
    requested_corner = _normalize_region_corner(region_corner)
    layers: list[RegionSceneLayerOut] = []

    for b in candidates:
        b_name = b.region_name.strip()
        b_corner = b.region_corner.strip()
        if region_name.strip() and b_name and b_name.casefold() != region_name.strip().casefold():
            continue
        if region_corner.strip() and b_corner and _normalize_region_corner(b_corner) != requested_corner:
            continue

        scene = db.query(Scene).filter(Scene.id == b.scene_id).one_or_none()
        if not scene or scene.status != "published" or scene.visibility not in {"unlisted", "public"}:
            continue
        if scene.current_revision < 1:
            continue

        rev = (
            db.query(SceneRevision)
            .filter(
                SceneRevision.scene_id == scene.id,
                SceneRevision.revision_number == scene.current_revision,
            )
            .one_or_none()
        )
        if not rev:
            continue

        links = db.query(RevisionAsset).filter(RevisionAsset.revision_id == rev.id).all()
        assets: list[AssetGrantOut] = []
        for link in links:
            raw_grant = new_opaque_id("gr_", 20)
            db.add(
                AssetGrant(
                    id=new_opaque_id("ag_"),
                    grant_hash=hash_token(raw_grant),
                    scene_id=scene.id,
                    revision_number=scene.current_revision,
                    asset_path=link.asset_path,
                    sha256=link.sha256,
                    gateway_id=b.gateway_id,
                    expires_at=datetime.now(timezone.utc) + timedelta(seconds=ASSET_GRANT_TTL * 3),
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

        manifest_data = json.loads(rev.manifest_json)
        ground_type = str(manifest_data.get("ground_type") or "ocean")
        ocean_enabled = bool(manifest_data.get("ocean_enabled", ground_type == "ocean"))
        env_settings = manifest_data.get("env_settings") if isinstance(manifest_data.get("env_settings"), dict) else {}

        layers.append(
            RegionSceneLayerOut(
                binding_id=b.id,
                scene_id=scene.id,
                title=scene.title,
                revision_number=scene.current_revision,
                parcel_id=b.parcel_id,
                anchor_position=[b.anchor_x, b.anchor_y, b.anchor_z],
                placement_mode=b.placement_mode or "parcel_center",
                offset=[b.offset_x or 0.0, b.offset_y or 0.0, b.offset_z or 0.0],
                rotation_yaw_deg=b.rotation_yaw_deg or 0.0,
                elevation_mode=b.elevation_mode or "parcel_ground",
                fixed_altitude_m=b.fixed_altitude_m,
                hide_outside_parcel=b.hide_outside_parcel,
                ground_type=ground_type,
                ocean_enabled=ocean_enabled,
                env_settings=env_settings,
                manifest=manifest_data,
                assets=assets,
            )
        )

    if layers:
        db.commit()
    return {"region_name": region_name, "layers": layers}



@public_router.get("/region-scenes")
def list_public_region_scenes(
    region_name: str = "",
    region_corner: str = "",
    db: Session = Depends(get_db),
):
    """Return enabled, published, unlisted or public InRealm Mode layers for a Region without requiring a gateway token."""
    from ..config import ASSET_GRANT_TTL, PUBLIC_BASE_URL
    from ..models import AssetGrant, RevisionAsset
    from ..schemas import AssetGrantOut, RegionSceneLayerOut

    candidates = (
        db.query(RegionBinding)
        .filter(RegionBinding.enabled.is_(True))
        .order_by(RegionBinding.id.asc())
        .all()
    )
    requested_corner = _normalize_region_corner(region_corner)
    layers: list[RegionSceneLayerOut] = []

    for b in candidates:
        b_name = b.region_name.strip()
        b_corner = b.region_corner.strip()
        if region_name.strip() and b_name and b_name.casefold() != region_name.strip().casefold():
            continue
        if region_corner.strip() and b_corner and _normalize_region_corner(b_corner) != requested_corner:
            continue

        scene = db.query(Scene).filter(Scene.id == b.scene_id).one_or_none()
        if not scene or scene.status != "published":
            continue
        if scene.current_revision < 1:
            continue

        rev = (
            db.query(SceneRevision)
            .filter(
                SceneRevision.scene_id == scene.id,
                SceneRevision.revision_number == scene.current_revision,
            )
            .one_or_none()
        )
        if not rev:
            continue

        links = db.query(RevisionAsset).filter(RevisionAsset.revision_id == rev.id).all()
        assets: list[AssetGrantOut] = []
        for link in links:
            raw_grant = new_opaque_id("gr_", 20)
            db.add(
                AssetGrant(
                    id=new_opaque_id("ag_"),
                    grant_hash=hash_token(raw_grant),
                    scene_id=scene.id,
                    revision_number=scene.current_revision,
                    asset_path=link.asset_path,
                    sha256=link.sha256,
                    gateway_id=b.gateway_id,
                    expires_at=datetime.now(timezone.utc) + timedelta(seconds=ASSET_GRANT_TTL * 3),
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

        manifest_obj = json.loads(rev.manifest_json or "{}")
        env_settings_obj = manifest_obj.get("env_settings") if isinstance(manifest_obj, dict) and isinstance(manifest_obj.get("env_settings"), dict) else {}
        audio_url_str = str(manifest_obj.get("audio_stream_url") or "") if isinstance(manifest_obj, dict) else ""

        layers.append(
            RegionSceneLayerOut(
                binding_id=b.id,
                scene_id=scene.id,
                title=scene.title,
                revision_number=scene.current_revision,
                parcel_id=b.parcel_id,
                anchor_position=[b.anchor_x, b.anchor_y, b.anchor_z],
                placement_mode=b.placement_mode or "parcel_center",
                offset=[b.offset_x or 0.0, b.offset_y or 0.0, b.offset_z or 0.0],
                rotation_yaw_deg=b.rotation_yaw_deg or 0.0,
                elevation_mode=b.elevation_mode or "parcel_ground",
                fixed_altitude_m=b.fixed_altitude_m,
                env_settings=env_settings_obj,
                audio_stream_url=audio_url_str,
                hide_outside_parcel=b.hide_outside_parcel,
                ground_type=str(manifest_obj.get("ground_type") or "ocean"),
                ocean_enabled=bool(manifest_obj.get("ocean_enabled", str(manifest_obj.get("ground_type") or "ocean") == "ocean")),
                manifest=manifest_obj,
                assets=assets,
            )
        )

    if layers:
        db.commit()
    return {"region_name": region_name, "layers": layers}





@router.post("/rezzer-sync", response_model=RezzerSyncResponse)
def sync_rezzer_scene(
    body: RezzerSyncRequest,
    gateway: GatewayCredential = Depends(resolve_gateway),
    db: Session = Depends(get_db),
) -> RezzerSyncResponse:
    """Bidirectional sync between SL In-World Scene Rezzer Box and InRealm2 RegionBinding."""
    binding: RegionBinding | None = None
    if body.binding_id > 0:
        binding = (
            db.query(RegionBinding)
            .filter(
                RegionBinding.id == body.binding_id,
                RegionBinding.gateway_id == gateway.id,
            )
            .one_or_none()
        )
    else:
        candidates = (
            db.query(RegionBinding)
            .filter(RegionBinding.gateway_id == gateway.id)
            .order_by(RegionBinding.id.asc())
            .all()
        )
        req_region = body.region_name.strip().casefold()
        req_parcel = body.parcel_id.strip().casefold()
        for c in candidates:
            c_region = c.region_name.strip().casefold()
            c_parcel = c.parcel_id.strip().casefold()
            if req_region and c_region and c_region != req_region:
                continue
            if req_parcel and c_parcel and c_parcel != req_parcel:
                continue
            binding = c
            break

    if binding is None:
        raise HTTPException(status_code=404, detail="No matching RegionBinding found for this gateway")

    matched_preset = False
    msg = "poll_ok"

    if body.action == "select" and body.rezzer_scene_name.strip():
        target_name = body.rezzer_scene_name.strip()
        presets = (
            db.query(RezzerScenePreset)
            .filter(
                RezzerScenePreset.binding_id == binding.id,
                RezzerScenePreset.owner_id == gateway.owner_id,
            )
            .all()
        )
        matched = next(
            (p for p in presets if p.rezzer_scene_name.strip().casefold() == target_name.casefold()),
            None,
        )
        if matched is not None:
            binding.scene_id = matched.inrealm_scene_id
            binding.active_rezzer_scene = matched.rezzer_scene_name
            matched_preset = True
            msg = f"Switched InRealm scene to {matched.inrealm_scene_id}"
        else:
            binding.active_rezzer_scene = target_name
            msg = "No paired InRealm preset for this rezzer scene; kept current cloud scene"

    if body.auto_toggle_binding:
        binding.enabled = bool(body.occupied)

    db.add(binding)
    db.commit()
    db.refresh(binding)

    return RezzerSyncResponse(
        ok=True,
        binding_id=binding.id,
        region_name=binding.region_name,
        active_rezzer_scene=binding.active_rezzer_scene or "",
        inrealm_scene_id=binding.scene_id,
        enabled=binding.enabled,
        matched_preset=matched_preset,
        message=msg,
    )
