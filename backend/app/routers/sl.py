"""Second Life region presence handoff."""
from __future__ import annotations

import json
import os
import re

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
from ..models import GatewayCredential, PreviewTicket, RegionBinding, Scene, SceneRevision
from ..schemas import (
    AnchorCommandRequest,
    AnchorCommandResponse,
    EnvSettingsSaveRequest,
    EnvSettingsSaveResponse,
    RegionPresenceRequest,
    RegionPresenceResponse,
)
from ..security import hash_token, new_opaque_id, resolve_gateway
from ..services.rate_limit import check_rate_scopes

router = APIRouter(prefix="/api/v1/sl", tags=["secondlife"])
public_router = APIRouter(prefix="/api/v1/public", tags=["public"])


def _normalize_region_corner(value: str) -> tuple[float, float, float] | str:
    raw = value.strip()
    if not raw:
        return ""
    try:
        parts = raw.strip("<>").split(",")
        if len(parts) != 3:
            return raw.casefold()
        return tuple(round(float(part.strip()), 3) for part in parts)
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

        layers.append(
            RegionSceneLayerOut(
                binding_id=b.id,
                scene_id=scene.id,
                title=scene.title,
                revision_number=scene.current_revision,
                parcel_id=b.parcel_id,
                anchor_position=[b.anchor_x, b.anchor_y, b.anchor_z],
                layer_radius_z=float(getattr(b, "layer_radius_z", 30.0) or 30.0),
                audio_stream_url=getattr(b, "audio_stream_url", "") or "",
                env_settings=(json.loads(b.env_settings_json) if getattr(b, "env_settings_json", None) else {}),
                hide_outside_parcel=b.hide_outside_parcel,
                ocean_enabled=(getattr(b, "ground_type", "ocean") == "ocean") and bool(getattr(b, "ocean_enabled", True)),
                ground_type=(getattr(b, "ground_type", None) or ("ocean" if getattr(b, "ocean_enabled", True) else "none")),
                manifest=json.loads(rev.manifest_json),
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
    """Public read-only endpoint returning enabled, published InRealm Mode layers for a Region (no token required)."""
    from ..config import ASSET_GRANT_TTL, PUBLIC_BASE_URL
    from ..models import AssetGrant, RevisionAsset
    from ..schemas import AssetGrantOut, RegionSceneLayerOut

    if not region_name.strip():
        return {"region_name": "", "layers": []}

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
        if not b_name or b_name.casefold() != region_name.strip().casefold():
            continue
        if region_corner.strip() and b_corner and _normalize_region_corner(b_corner) != requested_corner:
            continue

        scene = db.query(Scene).filter(Scene.id == b.scene_id).one_or_none()
        if not scene:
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

        layers.append(
            RegionSceneLayerOut(
                binding_id=b.id,
                scene_id=scene.id,
                title=scene.title,
                revision_number=scene.current_revision,
                parcel_id=b.parcel_id,
                anchor_position=[b.anchor_x, b.anchor_y, b.anchor_z],
                layer_radius_z=float(getattr(b, "layer_radius_z", 30.0) or 30.0),
                audio_stream_url=getattr(b, "audio_stream_url", "") or "",
                env_settings=(json.loads(b.env_settings_json) if getattr(b, "env_settings_json", None) else {}),
                hide_outside_parcel=b.hide_outside_parcel,
                ocean_enabled=(getattr(b, "ground_type", "ocean") == "ocean") and bool(getattr(b, "ocean_enabled", True)),
                ground_type=(getattr(b, "ground_type", None) or ("ocean" if getattr(b, "ocean_enabled", True) else "none")),
                manifest=json.loads(rev.manifest_json),
                assets=assets,
            )
        )

    if layers:
        db.commit()
    return {"region_name": region_name, "layers": layers}


_ANCHOR_CMD_RE = re.compile(
    r"^\s*(?:/?inrealm\s+)?(?:(up|raise|升高|上移|\+)\s*([0-9]+(?:\.[0-9]+)?)|"
    r"(down|lower|降低|下移|-)\s*([0-9]+(?:\.[0-9]+)?)|"
    r"(z|height|高度|set)\s*(-?[0-9]+(?:\.[0-9]+)?))\s*$",
    re.IGNORECASE,
)


def parse_anchor_command(message: str) -> tuple[str, float]:
    """Parse an SL chat command into ('relative', delta) or ('absolute', target_z)."""
    match = _ANCHOR_CMD_RE.match(message or "")
    if not match:
        raise ValueError(
            "Unrecognized anchor command. Examples: '/inrealm up 1.5', '/inrealm down 2', '/inrealm z 52', '升高 1', '降低 0.5', '高度 51'."
        )
    if match.group(1) is not None:
        return ("relative", float(match.group(2)))
    if match.group(3) is not None:
        return ("relative", -float(match.group(4)))
    return ("absolute", float(match.group(6)))


def _is_speaker_authorized(speaker_uuid: str) -> bool:
    allow_raw = os.getenv("INREALM_EDITOR_AVATAR_UUIDS", "").strip()
    if not allow_raw:
        # No allowlist configured: rely on gateway token authentication.
        return True
    allowed = {item.strip().lower() for item in allow_raw.split(",") if item.strip()}
    return speaker_uuid.strip().lower() in allowed


@router.post("/anchor-command", response_model=AnchorCommandResponse)
def apply_anchor_command(
    body: AnchorCommandRequest,
    gateway: GatewayCredential = Depends(resolve_gateway),
    db: Session = Depends(get_db),
) -> AnchorCommandResponse:
    """Update a bound Scene's anchor_z from an authorized SL chat command."""
    if not _is_speaker_authorized(body.speaker_uuid):
        raise HTTPException(
            status_code=403,
            detail="Speaker UUID is not authorized to adjust InRealm scene height",
        )

    raw_msg = body.message.strip()
    parts = raw_msg.split()
    axis = "z"
    mode = "relative"
    value = 0.0

    if len(parts) >= 2 and parts[0].lower() in {
        "north", "south", "east", "west",
        "forward", "back", "left", "right",
        "前", "后", "左", "右",
    }:
        verb = parts[0].lower()
        try:
            amount = float(parts[1])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid offset value: {parts[1]}") from exc
        if verb in {"north", "forward", "前"}:
            axis, value = "y", amount
        elif verb in {"south", "back", "后"}:
            axis, value = "y", -amount
        elif verb in {"east", "right", "右"}:
            axis, value = "x", amount
        elif verb in {"west", "left", "左"}:
            axis, value = "x", -amount
    else:
        try:
            mode, value = parse_anchor_command(raw_msg)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    binding: RegionBinding | None = None
    if body.binding_id is not None:
        binding = (
            db.query(RegionBinding)
            .filter(
                RegionBinding.id == body.binding_id,
                RegionBinding.gateway_id == gateway.id,
                RegionBinding.enabled.is_(True),
            )
            .one_or_none()
        )
    else:
        binding = _select_region_binding(db, gateway.id, body.region_name, body.region_corner)

    if not binding:
        raise HTTPException(status_code=404, detail="No enabled InRealm scene binding for this gateway/region")

    old_z = float(binding.anchor_z)
    if axis == "x":
        old_x = float(binding.anchor_x)
        new_x = round(max(0.0, min(256.0, old_x + value)), 3)
        delta = round(new_x - old_x, 3)
        binding.anchor_x = new_x
        new_z = old_z
        msg = f"anchor_x updated: {old_x:.2f} -> {new_x:.2f} ({delta:+.2f}m)"
    elif axis == "y":
        old_y = float(binding.anchor_y)
        new_y = round(max(0.0, min(256.0, old_y + value)), 3)
        delta = round(new_y - old_y, 3)
        binding.anchor_y = new_y
        new_z = old_z
        msg = f"anchor_y updated: {old_y:.2f} -> {new_y:.2f} ({delta:+.2f}m)"
    else:
        target_z = old_z + value if mode == "relative" else value
        new_z = round(max(-50.0, min(4096.0, target_z)), 3)
        delta = round(new_z - old_z, 3)
        binding.anchor_z = new_z
        msg = f"anchor_z updated: {old_z:.2f} -> {new_z:.2f} ({delta:+.2f}m)"

    db.add(binding)
    db.commit()
    db.refresh(binding)

    return AnchorCommandResponse(
        binding_id=binding.id,
        scene_id=binding.scene_id,
        region_name=binding.region_name,
        old_anchor_z=old_z,
        new_anchor_z=new_z,
        delta=delta,
        mode=mode,
        message=msg,
    )


@router.post("/env-settings", response_model=EnvSettingsSaveResponse)
def save_env_settings(
    body: EnvSettingsSaveRequest,
    gateway: GatewayCredential = Depends(resolve_gateway),
    db: Session = Depends(get_db),
) -> EnvSettingsSaveResponse:
    """Persist shared InRealm environment settings & optional floor radio stream URL for everyone entering this scene."""
    if not _is_speaker_authorized(body.speaker_uuid):
        raise HTTPException(
            status_code=403,
            detail="Speaker UUID is not authorized to save InRealm scene environment settings",
        )

    rows = (
        db.query(RegionBinding)
        .filter(
            RegionBinding.gateway_id == gateway.id,
            RegionBinding.enabled.is_(True),
        )
        .all()
    )
    target_region = body.region_name.strip().lower()
    binding = next((r for r in rows if (r.region_name or "").strip().lower() == target_region), None)
    if not binding:
        raise HTTPException(status_code=404, detail="No enabled InRealm scene binding for this gateway/region")

    existing: dict = {}
    if getattr(binding, "env_settings_json", None):
        try:
            parsed = json.loads(binding.env_settings_json)
            if isinstance(parsed, dict):
                existing = parsed
        except Exception:
            existing = {}

    if isinstance(body.env_settings, dict):
        existing.update(body.env_settings)
    binding.env_settings_json = json.dumps(existing)

    if body.audio_stream_url is not None:
        binding.audio_stream_url = body.audio_stream_url.strip()

    db.add(binding)
    db.commit()
    db.refresh(binding)

    return EnvSettingsSaveResponse(
        binding_id=binding.id,
        scene_id=binding.scene_id,
        region_name=binding.region_name,
        audio_stream_url=binding.audio_stream_url or "",
        env_settings=existing,
        message="Saved scene environment settings for all visitors.",
    )
