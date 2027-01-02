"""Scene authoring, revisions, and asset upload."""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from sqlalchemy import update
from sqlalchemy.orm import Session

from ..config import MAX_ASSET_BYTES
from ..database import get_db
from ..models import Asset, RevisionAsset, Scene, SceneAvatarGrant, SceneRevision
from ..schemas import AssetIntegrityAuditIn, AssetIntegrityAuditOut, AssetIntegrityAuditItem, AssetRepairOut, RevisionCompareOut, RevisionCreate, RevisionOut, SceneAssetInventoryOut, SceneAssetOut, SceneCreate, SceneOut, SceneUpdate
from ..security import new_opaque_id, require_owner
from .. import storage
from ..services.asset_quota import register_asset
from ..services.digest_lock import digest_lock, digest_locks
from ..services.upload_intents import build_upload_intent, transition_upload_intent
from ..services.blob_audit import verify_referenced_blobs
from ..services.rate_limit import check_rate_scopes

router = APIRouter(prefix="/api/v1/scenes", tags=["scenes"])

_MEDIA_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]{0,62}/[a-z0-9][a-z0-9!#$&^_.+-]{0,62}$")


def _normalize_media_type(content_type: str | None) -> str:
    media = (content_type or "application/octet-stream").split(";", 1)[0].strip().lower()
    if len(media) > 128 or not _MEDIA_TYPE_RE.fullmatch(media):
        raise HTTPException(status_code=400, detail="Invalid asset media type")
    return media


def _validate_asset_path(asset_path: str) -> None:
    parts = asset_path.split("/")
    if (
        not asset_path
        or len(asset_path) > 512
        or asset_path.startswith("/")
        or "\\" in asset_path
        or "\x00" in asset_path
        or any(part in ("", ".", "..") for part in parts)
    ):
        raise HTTPException(status_code=400, detail="Invalid asset path")


def _scene_out(s: Scene) -> SceneOut:
    return SceneOut(
        id=s.id,
        owner_id=s.owner_id,
        title=s.title,
        description=s.description,
        visibility=s.visibility,
        status=s.status,
        current_revision=s.current_revision,
        source_scene_id=s.source_scene_id,
        created_at=s.created_at,
        updated_at=s.updated_at,
    )


@router.post("", response_model=SceneOut, status_code=201)
def create_scene(
    body: SceneCreate,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> SceneOut:
    scene_id = new_opaque_id("scene_")
    scene = Scene(
        id=scene_id,
        owner_id=owner_id,
        title=body.title.strip(),
        description=body.description or "",
        visibility=body.visibility,
    )
    db.add(scene)
    db.commit()
    db.refresh(scene)
    return _scene_out(scene)


def _get_owned_scene(db: Session, scene_id: str, owner_id: str) -> Scene | None:
    q = db.query(Scene).filter(Scene.id == scene_id)
    if owner_id != "local-owner":
        q = q.filter(Scene.owner_id.in_([owner_id, "owner_builtin", "local-owner"]))
    return q.one_or_none()


@router.get("", response_model=list[SceneOut])
def list_scenes(
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> list[SceneOut]:
    from ..models import GatewayCredential

    q = db.query(Scene)
    if owner_id != "local-owner":
        q = q.filter(Scene.owner_id.in_([owner_id, "owner_builtin", "local-owner"]))
    rows = q.order_by(Scene.updated_at.desc()).all()
    scene_ids = [s.id for s in rows]
    rev_info: dict[tuple[str, int], tuple[str, int, dict[str, bool], bool, str | None, str | None, str]] = {}
    existing_scene_ids = set(scene_ids)
    if scene_ids:
        revs = db.query(SceneRevision).filter(SceneRevision.scene_id.in_(scene_ids)).all()
        for rv in revs:
            try:
                m = json.loads(rv.manifest_json or "{}")
                gt = str(m.get("ground_type") or "")
                mc = len(((m.get("content") or {}).get("models")) or [])
                raw_tier = str(m.get("tier") or "").strip().lower()
                tier_val = "basic" if raw_tier == "basic" else "full"
                imago_standalone = bool(m.get("imago_standalone", False))
                linked_imago = str(m.get("linked_imago_scene_id") or "").strip() or None
                if linked_imago and linked_imago not in existing_scene_ids:
                    linked_imago = None
                source_viewer = str(m.get("source_viewer_scene_id") or "").strip() or None
                if source_viewer and source_viewer not in existing_scene_ids:
                    source_viewer = None
                raw_caps = m.get("capabilities") if isinstance(m.get("capabilities"), dict) else None
                if raw_caps is not None:
                    c_lake = bool(raw_caps.get("lake", False)) or (bool(raw_caps.get("river_lake", False)) and not bool(raw_caps.get("river", False)))
                    c_river = bool(raw_caps.get("river", False))
                    caps = {
                        "sky": bool(raw_caps.get("sky", True)),
                        "ocean": bool(raw_caps.get("ocean", gt == "ocean")),
                        "lake": c_lake,
                        "river": c_river,
                        "river_lake": bool(c_lake or c_river),
                        "season": bool(raw_caps.get("season", False)),
                        "wind": bool(raw_caps.get("wind", False)),
                        "foliage_scale": bool(raw_caps.get("foliage_scale", False)),
                        "weather_rain": bool(raw_caps.get("weather_rain", True)),
                        "weather_snow": bool(raw_caps.get("weather_snow", True)),
                    }
                else:
                    is_stream = gt in ("stream_valley", "alpine_valley")
                    caps = {
                        "sky": True,
                        "ocean": bool(m.get("ocean_enabled", gt != "land_only")),
                        "lake": False,
                        "river": is_stream,
                        "river_lake": is_stream,
                        "season": False,
                        "wind": False,
                        "foliage_scale": False,
                        "weather_rain": True,
                        "weather_snow": True,
                    }
            except Exception:
                gt, mc, caps = "", 0, {"sky": True, "ocean": True, "lake": False, "river": False, "river_lake": False, "season": False, "wind": False, "foliage_scale": False, "weather_rain": True, "weather_snow": True}
                imago_standalone, linked_imago, source_viewer, tier_val = False, None, None, "full"
            rev_info[(rv.scene_id, rv.revision_number)] = (gt, mc, caps, imago_standalone, linked_imago, source_viewer, tier_val)

    # Resolve avatar:<uuid> owner_ids to friendly SL avatar names
    avatar_name_by_owner: dict[str, str] = {}
    avatar_owner_keys = {s.owner_id for s in rows if (s.owner_id or "").startswith("avatar:")}
    if avatar_owner_keys:
        gws = (
            db.query(GatewayCredential)
            .filter(GatewayCredential.owner_id.in_(avatar_owner_keys))
            .all()
        )
        for gw in gws:
            lbl = (gw.label or "").strip()
            if lbl.lower().startswith("avatar:"):
                lbl = lbl[len("avatar:"):].strip()
            if lbl:
                avatar_name_by_owner[gw.owner_id] = lbl

    out: list[SceneOut] = []
    for s in rows:
        item = _scene_out(s)
        gt, mc, caps, imago_standalone, linked_imago, source_viewer, tier_val = rev_info.get(
            (s.id, s.current_revision),
            ("", 0, {"sky": True, "ocean": True, "lake": False, "river": False, "river_lake": False, "season": False, "wind": False, "foliage_scale": False, "weather_rain": True, "weather_snow": True}, False, None, None, "full"),
        )
        sid_low = (s.id or "").strip().lower()
        title_low = (s.title or "").strip().lower()
        if tier_val != "basic" and (sid_low.startswith("basic_") or title_low.startswith("basic -") or title_low.startswith("basic:")):
            tier_val = "basic"
        item.ground_type = gt
        item.model_count = mc
        item.tier = tier_val
        item.capabilities = caps
        item.imago_standalone = imago_standalone
        item.linked_imago_scene_id = linked_imago
        item.source_viewer_scene_id = source_viewer
        oid = (s.owner_id or "").strip()
        if oid.startswith("avatar:"):
            cname = avatar_name_by_owner.get(oid, "")
            if not cname:
                desc = (s.description or "").strip()
                marker = "saved by "
                idx = desc.lower().find(marker)
                if idx >= 0:
                    cname = desc[idx + len(marker):].strip()
            item.creator_name = cname or oid[len("avatar:"):]
        else:
            item.creator_name = "管理员"
        out.append(item)
    return out


@router.get("/{scene_id}", response_model=SceneOut)
def get_scene(
    scene_id: str,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> SceneOut:
    scene = _get_owned_scene(db, scene_id, owner_id)
    if not scene:
        raise HTTPException(status_code=404, detail="Scene not found")
    return _scene_out(scene)


@router.patch("/{scene_id}", response_model=SceneOut)
def update_scene(
    scene_id: str,
    body: SceneUpdate,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> SceneOut:
    scene = _get_owned_scene(db, scene_id, owner_id)
    if not scene:
        raise HTTPException(status_code=404, detail="Scene not found")
    if body.title is not None:
        scene.title = body.title.strip()
    if body.description is not None:
        scene.description = body.description
    if body.visibility is not None:
        scene.visibility = body.visibility
    if body.status is not None:
        scene.status = body.status
    scene.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(scene)
    return _scene_out(scene)


@router.get("/{scene_id}/avatar-grants")
def list_scene_avatar_grants(
    scene_id: str,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> dict:
    scene = _get_owned_scene(db, scene_id, owner_id)
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")
    rows = (
        db.query(SceneAvatarGrant)
        .filter(SceneAvatarGrant.scene_id == scene_id, SceneAvatarGrant.enabled.is_(True))
        .order_by(SceneAvatarGrant.created_at.asc())
        .all()
    )
    return {"scene_id": scene_id, "grants": [
        {"grant_id": row.id, "avatar_uuid": row.avatar_uuid, "created_at": row.created_at}
        for row in rows
    ]}


@router.put("/{scene_id}/avatar-grants/{avatar_uuid}", status_code=201)
def grant_scene_avatar(
    scene_id: str,
    avatar_uuid: str,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> dict:
    scene = _get_owned_scene(db, scene_id, owner_id)
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")
    try:
        normalized_uuid = str(uuid.UUID(avatar_uuid.strip())).lower()
    except (ValueError, AttributeError):
        raise HTTPException(status_code=422, detail="Avatar UUID must be a valid UUID")
    row = db.query(SceneAvatarGrant).filter(
        SceneAvatarGrant.scene_id == scene_id,
        SceneAvatarGrant.avatar_uuid == normalized_uuid,
    ).one_or_none()
    if row is None:
        row = SceneAvatarGrant(
            id=new_opaque_id("sag_"),
            scene_id=scene_id,
            avatar_uuid=normalized_uuid,
            granted_by_owner_id=owner_id,
            enabled=True,
        )
        db.add(row)
    else:
        row.enabled = True
        row.revoked_at = None
        row.granted_by_owner_id = owner_id
    db.commit()
    return {"scene_id": scene_id, "avatar_uuid": normalized_uuid, "enabled": True}


@router.delete("/{scene_id}/avatar-grants/{avatar_uuid}")
def revoke_scene_avatar(
    scene_id: str,
    avatar_uuid: str,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> dict:
    scene = _get_owned_scene(db, scene_id, owner_id)
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")
    try:
        normalized_uuid = str(uuid.UUID(avatar_uuid.strip())).lower()
    except (ValueError, AttributeError):
        raise HTTPException(status_code=422, detail="Avatar UUID must be a valid UUID")
    row = db.query(SceneAvatarGrant).filter(
        SceneAvatarGrant.scene_id == scene_id,
        SceneAvatarGrant.avatar_uuid == normalized_uuid,
        SceneAvatarGrant.enabled.is_(True),
    ).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Active scene avatar grant not found")
    row.enabled = False
    row.revoked_at = datetime.now(timezone.utc)
    db.commit()
    return {"scene_id": scene_id, "avatar_uuid": normalized_uuid, "enabled": False}


@router.post("/{scene_id}/duplicate", response_model=SceneOut, status_code=201)
def duplicate_scene(
    scene_id: str,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> SceneOut:
    source = db.query(Scene).filter(Scene.id == scene_id, Scene.owner_id == owner_id).one_or_none()
    if not source:
        raise HTTPException(status_code=404, detail="Scene not found")

    source_revision = None
    if source.current_revision > 0:
        source_revision = (
            db.query(SceneRevision)
            .filter(
                SceneRevision.scene_id == source.id,
                SceneRevision.revision_number == source.current_revision,
            )
            .one_or_none()
        )
    protected_digests = {asset.sha256 for asset in source.assets}
    if source_revision is not None:
        protected_digests.update(link.sha256 for link in source_revision.asset_links)

    # Every new Asset and RevisionAsset reference is created while holding
    # the same digest locks used by uploads and the future collector.
    with digest_locks(protected_digests):
        new_id = new_opaque_id("scene_")
        copy = Scene(
            id=new_id,
            owner_id=owner_id,
            title=f"{source.title} (copy)",
            description=source.description,
            visibility=source.visibility,
            status="draft",
            source_scene_id=source.id,
        )
        db.add(copy)
        for asset in source.assets:
            db.add(
                Asset(
                    scene_id=new_id,
                    asset_path=asset.asset_path,
                    sha256=asset.sha256,
                    size_bytes=asset.size_bytes,
                    media_type=asset.media_type,
                )
            )
        if source_revision is not None:
            manifest = json.loads(source_revision.manifest_json)
            if "scene" in manifest and isinstance(manifest["scene"], dict):
                manifest["scene"]["id"] = new_id
                manifest["scene"]["sourceSceneId"] = source.id
                manifest["scene"]["title"] = copy.title
            new_rev = SceneRevision(
                scene_id=new_id,
                revision_number=1,
                manifest_json=json.dumps(manifest, ensure_ascii=False),
            )
            db.add(new_rev)
            db.flush()
            for link in source_revision.asset_links:
                db.add(
                    RevisionAsset(
                        revision_id=new_rev.id,
                        asset_path=link.asset_path,
                        sha256=link.sha256,
                        size_bytes=link.size_bytes,
                        media_type=link.media_type,
                    )
                )
            copy.current_revision = 1
        db.commit()
        db.refresh(copy)
        return _scene_out(copy)


@router.get(
    "/{scene_id}/assets",
    response_model=SceneAssetInventoryOut,
    responses={401: {"description": "Owner authentication required"}, 404: {"description": "Scene not found"}},
)
def list_scene_assets(
    scene_id: str,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> SceneAssetInventoryOut:
    """List uploaded assets and immutable revision references for one owned Scene."""
    scene = _get_owned_scene(db, scene_id, owner_id)
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")

    # Asset rows include uploads not yet used by a revision. RevisionAsset rows
    # are the authoritative immutable history and are included independently
    # so the inventory does not hide a historical reference if metadata drifted.
    inventory: dict[tuple[str, str], dict] = {}
    uploaded = (
        db.query(Asset)
        .filter(Asset.scene_id == scene_id)
        .order_by(Asset.asset_path.asc(), Asset.created_at.desc(), Asset.id.desc())
        .all()
    )
    for row in uploaded:
        key = (row.asset_path, row.sha256)
        entry = inventory.setdefault(key, {
            "path": row.asset_path,
            "sha256": row.sha256,
            "size_bytes": row.size_bytes,
            "media_type": row.media_type,
            "uploaded_at": row.created_at,
            "revision_numbers": set(),
        })
        if entry["uploaded_at"] is None or row.created_at > entry["uploaded_at"]:
            entry["uploaded_at"] = row.created_at

    referenced = (
        db.query(RevisionAsset, SceneRevision.revision_number)
        .join(SceneRevision, RevisionAsset.revision_id == SceneRevision.id)
        .filter(SceneRevision.scene_id == scene_id)
        .order_by(RevisionAsset.asset_path.asc(), SceneRevision.revision_number.asc())
        .all()
    )
    for link, revision_number in referenced:
        key = (link.asset_path, link.sha256)
        entry = inventory.setdefault(key, {
            "path": link.asset_path,
            "sha256": link.sha256,
            "size_bytes": link.size_bytes,
            "media_type": link.media_type,
            "uploaded_at": None,
            "revision_numbers": set(),
        })
        entry["revision_numbers"].add(revision_number)

    current_revision = (
        db.query(SceneRevision)
        .filter(
            SceneRevision.scene_id == scene_id,
            SceneRevision.revision_number == scene.current_revision,
        )
        .one_or_none()
        if scene.current_revision > 0 else None
    )
    current_links: dict[str, RevisionAsset] = {}
    manifest_references: list[dict] = []
    missing_revision_links: list[str] = []
    missing_metadata_assets: list[str] = []
    manifest_validation_error: str | None = None

    if scene.current_revision > 0 and current_revision is None:
        manifest_validation_error = "Current revision record is missing"

    if current_revision is not None:
        try:
            from packages.scene_pack.inrealm_scene_pack import (
                validate_manifest,
                validate_v2_scene_manifest,
            )

            manifest = json.loads(current_revision.manifest_json)
            if manifest.get("formatVersion") == 2:
                manifest_paths = sorted(validate_v2_scene_manifest(manifest))
            else:
                manifest_paths = sorted(validate_manifest(manifest))
            current_rows = (
                db.query(RevisionAsset)
                .filter(RevisionAsset.revision_id == current_revision.id)
                .all()
            )
            current_links = {row.asset_path: row for row in current_rows}
            uploaded_pairs = {(row.asset_path, row.sha256) for row in uploaded}
            for path in manifest_paths:
                link = current_links.get(path)
                if link is None:
                    missing_revision_links.append(path)
                metadata_present = bool(
                    link and (path, link.sha256) in uploaded_pairs
                )
                if link and not metadata_present:
                    missing_metadata_assets.append(path)
                manifest_references.append({
                    "path": path,
                    "sha256": link.sha256 if link else None,
                    "revision_linked": link is not None,
                    "upload_metadata_present": metadata_present,
                })
        except Exception as exc:
            # Preserve the inventory even if persisted manifest metadata is
            # unexpectedly invalid; surface the issue instead of hiding it.
            manifest_validation_error = str(exc)

    current_pairs = {
        (path, row.sha256) for path, row in current_links.items()
    }

    assets = [
        SceneAssetOut(
            path=entry["path"],
            sha256=entry["sha256"],
            size_bytes=entry["size_bytes"],
            media_type=entry["media_type"],
            uploaded_at=entry["uploaded_at"],
            referenced_by_revisions=sorted(entry["revision_numbers"]),
            referenced=bool(entry["revision_numbers"]),
            current_revision_referenced=(entry["path"], entry["sha256"]) in current_pairs,
        )
        for _, entry in sorted(inventory.items(), key=lambda item: (item[0][0], item[0][1]))
    ]
    referenced_count = sum(asset.referenced for asset in assets)
    return SceneAssetInventoryOut(
        scene_id=scene_id,
        current_revision=scene.current_revision,
        total_assets=len(assets),
        referenced_assets=referenced_count,
        unreferenced_assets=len(assets) - referenced_count,
        manifest_references=manifest_references,
        manifest_missing_revision_links=missing_revision_links,
        manifest_missing_metadata_assets=missing_metadata_assets,
        manifest_validation_error=manifest_validation_error,
        assets=assets,
    )



@router.post("/{scene_id}/assets/integrity-audit", response_model=AssetIntegrityAuditOut)
def audit_scene_asset_integrity(
    scene_id: str,
    body: AssetIntegrityAuditIn,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> AssetIntegrityAuditOut:
    """Read-only, bounded verification of this owner's Scene-referenced blobs."""
    scene = _get_owned_scene(db, scene_id, owner_id)
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")

    # Separate owner+scene buckets prevent one tenant from consuming another's audit budget.
    check_rate_scopes([(f"asset-integrity:{owner_id}:{scene_id}", 6)], window_s=60)

    entries: dict[str, dict] = {}
    uploaded = db.query(Asset).filter(Asset.scene_id == scene_id).all()
    for row in uploaded:
        item = entries.setdefault(row.sha256, {
            "sha256": row.sha256, "size_bytes": row.size_bytes, "paths": set(), "revisions": set()
        })
        item["paths"].add(row.asset_path)
    linked = (
        db.query(RevisionAsset, SceneRevision.revision_number)
        .join(SceneRevision, RevisionAsset.revision_id == SceneRevision.id)
        .filter(SceneRevision.scene_id == scene_id)
        .all()
    )
    for link, revision_number in linked:
        item = entries.setdefault(link.sha256, {
            "sha256": link.sha256, "size_bytes": link.size_bytes, "paths": set(), "revisions": set()
        })
        item["paths"].add(link.asset_path)
        item["revisions"].add(revision_number)

    digests = sorted(entries)
    selected = digests[body.offset:body.offset + body.limit]
    report = verify_referenced_blobs(selected, storage.get_bytes)
    status_by_digest = {}
    for status_name in ("verified", "missing", "corrupt", "unavailable"):
        for digest in report[status_name]:
            status_by_digest[digest] = status_name

    items = [
        AssetIntegrityAuditItem(
            sha256=digest,
            size_bytes=entries[digest]["size_bytes"],
            paths=sorted(entries[digest]["paths"]),
            referenced_by_revisions=sorted(entries[digest]["revisions"]),
            status=status_by_digest[digest],
        )
        for digest in selected
    ]
    return AssetIntegrityAuditOut(
        scene_id=scene_id,
        offset=body.offset,
        limit=body.limit,
        total_digests=len(digests),
        checked_count=report["checked_count"],
        verified_count=report["verified_count"],
        missing_count=report["missing_count"],
        corrupt_count=report["corrupt_count"],
        unavailable_count=report["unavailable_count"],
        has_more=body.offset + len(selected) < len(digests),
        read_only=True,
        deletion_performed=False,
        assets=items,
    )


@router.post(
    "/{scene_id}/assets/repair/{asset_path:path}",
    response_model=AssetRepairOut,
    responses={
        400: {"description": "Invalid asset path"},
        401: {"description": "Owner authentication required"},
        404: {"description": "Scene or immutable revision asset reference not found"},
        413: {"description": "Uploaded asset exceeds the configured size limit"},
        422: {"description": "Invalid digest or uploaded bytes do not match immutable revision metadata"},
        429: {"description": "Owner/Scene repair rate limit exceeded"},
        503: {"description": "Storage could not write or verify the restored object"},
    },
)
async def repair_referenced_asset(
    scene_id: str,
    asset_path: str,
    revision_number: int,
    sha256: str,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
    file: UploadFile = File(...),
) -> AssetRepairOut:
    """Restore a missing/corrupt content-addressed object from an exact immutable revision reference."""
    scene = _get_owned_scene(db, scene_id, owner_id)
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")
    _validate_asset_path(asset_path)
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise HTTPException(status_code=422, detail="Invalid SHA-256 digest")
    check_rate_scopes([(f"asset-repair:{owner_id}:{scene_id}", 2)], window_s=60)

    reference = (
        db.query(RevisionAsset)
        .join(SceneRevision, RevisionAsset.revision_id == SceneRevision.id)
        .filter(
            SceneRevision.scene_id == scene_id,
            SceneRevision.revision_number == revision_number,
            RevisionAsset.asset_path == asset_path,
            RevisionAsset.sha256 == sha256,
        )
        .one_or_none()
    )
    if reference is None:
        raise HTTPException(status_code=404, detail="Immutable revision asset reference not found")

    data = await file.read(MAX_ASSET_BYTES + 1)
    if len(data) > MAX_ASSET_BYTES:
        raise HTTPException(status_code=413, detail=f"Asset exceeds {MAX_ASSET_BYTES} byte limit")
    if len(data) != reference.size_bytes:
        raise HTTPException(status_code=422, detail="Uploaded size does not match immutable revision metadata")
    if storage.sha256_bytes(data) != sha256:
        raise HTTPException(status_code=422, detail="Uploaded bytes do not match the immutable SHA-256 digest")

    # Only the exact bytes already named by immutable history can be restored.
    # This path deliberately does not create/update Asset, RevisionAsset or quota rows.
    with digest_lock(sha256):
        try:
            stored_digest = storage.put_bytes(data)
            if stored_digest != sha256:
                raise HTTPException(status_code=503, detail="Storage did not confirm the expected content digest")
            verified = storage.get_bytes(sha256)
        except HTTPException:
            raise
        except Exception:
            # Keep provider details out of the public response.
            raise HTTPException(status_code=503, detail="Storage could not write or verify the restored object") from None
        if verified is None or storage.sha256_bytes(verified) != sha256 or verified != data:
            raise HTTPException(status_code=503, detail="Stored object could not be verified after repair")

    return AssetRepairOut(
        scene_id=scene_id,
        asset_path=asset_path,
        revision_number=revision_number,
        sha256=sha256,
        size_bytes=len(data),
        restored=True,
        history_modified=False,
        quota_modified=False,
    )


@router.put("/{scene_id}/assets/{asset_path:path}")
async def upload_asset(
    scene_id: str,
    asset_path: str,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
    file: UploadFile = File(...),
) -> dict:
    scene = _get_owned_scene(db, scene_id, owner_id)
    if not scene:
        raise HTTPException(status_code=404, detail="Scene not found")
    _validate_asset_path(asset_path)
    # Read at most one byte over the configured limit; never buffer an unbounded upload.
    data = await file.read(MAX_ASSET_BYTES + 1)
    if len(data) > MAX_ASSET_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Asset exceeds {MAX_ASSET_BYTES} byte limit",
        )
    # Validate metadata before writing bytes to object storage; rejected requests
    # must not create unreferenced content-addressed objects.
    media = _normalize_media_type(file.content_type)
    # Compute the content address first, then reserve/register quota inside
    # the database transaction before writing the object. This prevents a
    # quota-rejected upload from creating an unbilled storage object.
    digest = storage.sha256_bytes(data)
    intent_id = new_opaque_id("upload_")
    intent = build_upload_intent(
        intent_id=intent_id, sha256=digest, owner_id=owner_id,
        scene_id=scene_id, asset_path=asset_path, size_bytes=len(data),
        media_type=media,
    )

    # Persist the intent before object-store I/O. The dedicated digest lock
    # remains held across ORM commits and storage writes.
    with digest_lock(digest):
        db.add(intent)
        db.commit()
        try:
            register_asset(
                db, owner_id=owner_id, scene_id=scene_id,
                asset_path=asset_path, sha256=digest,
                size_bytes=len(data), media_type=media,
            )
            stored_digest = storage.put_bytes(data)
            if stored_digest != digest:
                raise RuntimeError("Storage returned a digest that does not match the upload")
            if not transition_upload_intent(
                db, intent_id=intent_id, expected_state="pending", next_state="stored",
            ):
                raise RuntimeError("Upload intent changed before storage commit")
            # Asset/quota rows and the stored intent become durable together.
            db.commit()
            if not transition_upload_intent(
                db, intent_id=intent_id, expected_state="stored", next_state="committed",
            ):
                raise RuntimeError("Upload intent changed before finalization")
            db.commit()
        except ValueError as exc:
            db.rollback()
            try:
                if transition_upload_intent(
                    db, intent_id=intent_id, expected_state="pending", next_state="failed",
                ):
                    db.commit()
            except Exception:
                db.rollback()
            if "exceeds" in str(exc).lower():
                raise HTTPException(status_code=413, detail=str(exc)) from exc
            raise
        except Exception:
            db.rollback()
            # Leave a crash-window intent for reconciliation if the blob may
            # have been stored; never delete content-addressed bytes here.
            try:
                if transition_upload_intent(
                    db, intent_id=intent_id, expected_state="pending", next_state="failed",
                ):
                    db.commit()
            except Exception:
                db.rollback()
            raise
    return {
        "scene_id": scene_id,
        "asset_path": asset_path,
        "sha256": digest,
        "size_bytes": len(data),
        "media_type": media,
    }


@router.post("/{scene_id}/revisions", response_model=RevisionOut, status_code=201)
def create_revision(
    scene_id: str,
    body: RevisionCreate,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> RevisionOut:
    scene = _get_owned_scene(db, scene_id, owner_id)
    if not scene:
        raise HTTPException(status_code=404, detail="Scene not found")

    # Validate manifest with the shared Scene Pack library when available
    try:
        from packages.scene_pack.inrealm_scene_pack import (
            ScenePackError,
            validate_asset_bytes,
            validate_manifest,
        )

        refs = validate_manifest(body.manifest)
    except ImportError as exc:
        # Publishing must fail closed: the fallback path list would skip the
        # shared schema's full validation and could publish malformed manifests.
        raise HTTPException(
            status_code=503,
            detail="Scene Pack validator is unavailable",
        ) from exc
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Invalid manifest: {exc}") from exc

    # Ensure every referenced asset exists for this scene
    asset_map: dict[str, Asset] = {}
    for path in refs:
        # Prefer the newest matching path (highest id)
        row = (
            db.query(Asset)
            .filter(Asset.scene_id == scene_id, Asset.asset_path == path)
            .order_by(Asset.id.desc())
            .first()
        )
        if not row or not storage.exists(row.sha256):
            raise HTTPException(status_code=422, detail=f"Missing asset for path: {path}")
        # Scene Pack rules also apply to direct Cloud API uploads. Validate
        # glTF/GLB payloads at publish time so external buffer/image URIs
        # cannot bypass the self-contained asset policy.
        if path.startswith("assets/models/") and path.lower().endswith((".gltf", ".glb")):
            asset_data = storage.get_bytes(row.sha256)
            if asset_data is None:
                raise HTTPException(status_code=422, detail=f"Missing model bytes for path: {path}")
            try:
                validate_asset_bytes(path, asset_data)
            except ScenePackError as exc:
                raise HTTPException(
                    status_code=422,
                    detail=f"Invalid model asset {path}: {exc}",
                ) from exc
        asset_map[path] = row

    with digest_locks({asset.sha256 for asset in asset_map.values()}):
        # Claim the next revision number with compare-and-swap. Without this
        # conditional write, two concurrent publishes can both select the same
        # revision number and race into the unique constraint.
        previous_rev = scene.current_revision
        next_rev = previous_rev + 1
        now = datetime.now(timezone.utc)
        claimed = db.execute(
            update(Scene)
            .where(
                Scene.id == scene_id,
                Scene.owner_id == owner_id,
                Scene.current_revision == previous_rev,
            )
            .values(current_revision=next_rev, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        if claimed.rowcount != 1:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Scene revision changed; reload and retry",
            )
    
        # Stamp scene identity into manifest
        manifest = dict(body.manifest)
        scene_block = dict(manifest.get("scene") or {})
        scene_block["id"] = scene_id
        scene_block.setdefault("title", scene.title)
        scene_block["updatedAt"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        if "createdAt" not in scene_block:
            scene_block["createdAt"] = scene.created_at.strftime("%Y-%m-%dT%H:%M:%SZ")
        manifest["scene"] = scene_block
    
        rev = SceneRevision(
            scene_id=scene_id,
            revision_number=next_rev,
            manifest_json=json.dumps(manifest, ensure_ascii=False),
        )
        db.add(rev)
        db.flush()
        for path, asset in asset_map.items():
            db.add(
                RevisionAsset(
                    revision_id=rev.id,
                    asset_path=path,
                    sha256=asset.sha256,
                    size_bytes=asset.size_bytes,
                    media_type=asset.media_type,
                )
            )
        db.commit()
        db.refresh(rev)
        return RevisionOut(
            scene_id=scene_id,
            revision_number=next_rev,
            manifest=manifest,
            created_at=rev.created_at,
        )
    

@router.get("/{scene_id}/revisions", response_model=list[RevisionOut])
def list_revisions(
    scene_id: str,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> list[RevisionOut]:
    scene = _get_owned_scene(db, scene_id, owner_id)
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")
    rows = (
        db.query(SceneRevision)
        .filter(SceneRevision.scene_id == scene_id)
        .order_by(SceneRevision.revision_number.desc())
        .all()
    )
    return [
        RevisionOut(
            scene_id=scene_id,
            revision_number=row.revision_number,
            manifest=json.loads(row.manifest_json),
            created_at=row.created_at,
        )
        for row in rows
    ]


@router.post(
    "/{scene_id}/revisions/{revision_number}/restore",
    response_model=RevisionOut,
    status_code=201,
)
def restore_revision(
    scene_id: str,
    revision_number: int,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> RevisionOut:
    scene = _get_owned_scene(db, scene_id, owner_id)
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")
    source = (
        db.query(SceneRevision)
        .filter(
            SceneRevision.scene_id == scene_id,
            SceneRevision.revision_number == revision_number,
        )
        .one_or_none()
    )
    if source is None:
        raise HTTPException(status_code=404, detail="Revision not found")

    source_links = (
        db.query(RevisionAsset)
        .filter(RevisionAsset.revision_id == source.id)
        .order_by(RevisionAsset.asset_path.asc())
        .all()
    )
    source_assets = {link.asset_path: link for link in source_links}
    manifest = json.loads(source.manifest_json)
    try:
        from packages.scene_pack.inrealm_scene_pack import (
            ScenePackError,
            validate_asset_bytes,
            validate_manifest,
        )

        refs = validate_manifest(manifest)
    except ImportError as exc:
        raise HTTPException(
            status_code=503,
            detail="Scene Pack validator is unavailable",
        ) from exc
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Invalid historical manifest: {exc}") from exc

    if set(refs) != set(source_assets):
        raise HTTPException(
            status_code=422,
            detail="Historical revision asset snapshot does not match its manifest",
        )

    for asset_path, link in source_assets.items():
        if not storage.exists(link.sha256):
            raise HTTPException(status_code=422, detail=f"Historical asset is unavailable: {asset_path}")
        if asset_path.startswith("assets/models/") and asset_path.lower().endswith((".gltf", ".glb")):
            asset_data = storage.get_bytes(link.sha256)
            if asset_data is None:
                raise HTTPException(status_code=422, detail=f"Historical model bytes are unavailable: {asset_path}")
            try:
                validate_asset_bytes(asset_path, asset_data)
            except ScenePackError as exc:
                raise HTTPException(
                    status_code=422,
                    detail=f"Invalid historical model asset {asset_path}: {exc}",
                ) from exc

    with digest_locks({link.sha256 for link in source_links}):
        previous_rev = scene.current_revision
        next_rev = previous_rev + 1
        now = datetime.now(timezone.utc)
        claimed = db.execute(
            update(Scene)
            .where(
                Scene.id == scene_id,
                Scene.owner_id == owner_id,
                Scene.current_revision == previous_rev,
            )
            .values(current_revision=next_rev, updated_at=now)
            .execution_options(synchronize_session=False)
        )
        if claimed.rowcount != 1:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Scene revision changed; reload and retry",
            )

        restored_manifest = dict(manifest)
        scene_block = dict(restored_manifest.get("scene") or {})
        scene_block["id"] = scene_id
        scene_block.setdefault("title", scene.title)
        scene_block["updatedAt"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        restored_manifest["scene"] = scene_block
        restored = SceneRevision(
            scene_id=scene_id,
            revision_number=next_rev,
            manifest_json=json.dumps(restored_manifest, ensure_ascii=False),
        )
        db.add(restored)
        db.flush()
        for link in source_links:
            db.add(
                RevisionAsset(
                    revision_id=restored.id,
                    asset_path=link.asset_path,
                    sha256=link.sha256,
                    size_bytes=link.size_bytes,
                    media_type=link.media_type,
                )
            )
        db.commit()
        db.refresh(restored)
        return RevisionOut(
            scene_id=scene_id,
            revision_number=next_rev,
            manifest=restored_manifest,
            created_at=restored.created_at,
        )


def _manifest_changed_paths(left: object, right: object, path: str = "") -> list[str]:
    if type(left) is not type(right):
        return [path or "/"]
    if isinstance(left, dict):
        changed: list[str] = []
        keys = sorted(set(left) | set(right))
        for key in keys:
            escaped = str(key).replace("~", "~0").replace("/", "~1")
            child = f"{path}/{escaped}"
            if key not in left or key not in right:
                changed.append(child)
            else:
                changed.extend(_manifest_changed_paths(left[key], right[key], child))
        return changed
    if isinstance(left, list):
        if left == right:
            return []
        return [path or "/"]
    return [] if left == right else [path or "/"]


@router.get(
    "/{scene_id}/revisions/{from_revision}/compare/{to_revision}",
    response_model=RevisionCompareOut,
)
def compare_revisions(
    scene_id: str,
    from_revision: int,
    to_revision: int,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> RevisionCompareOut:
    scene = _get_owned_scene(db, scene_id, owner_id)
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")
    if from_revision < 1 or to_revision < 1 or from_revision == to_revision:
        raise HTTPException(status_code=422, detail="Two distinct positive revision numbers are required")

    revisions = (
        db.query(SceneRevision)
        .filter(
            SceneRevision.scene_id == scene_id,
            SceneRevision.revision_number.in_([from_revision, to_revision]),
        )
        .all()
    )
    by_number = {row.revision_number: row for row in revisions}
    if from_revision not in by_number or to_revision not in by_number:
        raise HTTPException(status_code=404, detail="Revision not found")

    left = by_number[from_revision]
    right = by_number[to_revision]
    left_manifest = json.loads(left.manifest_json)
    right_manifest = json.loads(right.manifest_json)
    left_assets = {
        row.asset_path: row.sha256
        for row in db.query(RevisionAsset).filter(RevisionAsset.revision_id == left.id).all()
    }
    right_assets = {
        row.asset_path: row.sha256
        for row in db.query(RevisionAsset).filter(RevisionAsset.revision_id == right.id).all()
    }

    added = [
        {"path": path, "to_sha256": right_assets[path]}
        for path in sorted(set(right_assets) - set(left_assets))
    ]
    removed = [
        {"path": path, "from_sha256": left_assets[path]}
        for path in sorted(set(left_assets) - set(right_assets))
    ]
    changed = [
        {
            "path": path,
            "from_sha256": left_assets[path],
            "to_sha256": right_assets[path],
        }
        for path in sorted(set(left_assets) & set(right_assets))
        if left_assets[path] != right_assets[path]
    ]
    return RevisionCompareOut(
        scene_id=scene_id,
        from_revision=from_revision,
        to_revision=to_revision,
        manifest_changed_paths=_manifest_changed_paths(left_manifest, right_manifest),
        assets_added=added,
        assets_removed=removed,
        assets_changed=changed,
    )


@router.get("/{scene_id}/revisions/{revision_number}", response_model=RevisionOut)
def get_revision(
    scene_id: str,
    revision_number: int,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> RevisionOut:
    scene = _get_owned_scene(db, scene_id, owner_id)
    if not scene:
        raise HTTPException(status_code=404, detail="Scene not found")
    rev = (
        db.query(SceneRevision)
        .filter(SceneRevision.scene_id == scene_id, SceneRevision.revision_number == revision_number)
        .one_or_none()
    )
    if not rev:
        raise HTTPException(status_code=404, detail="Revision not found")
    return RevisionOut(
        scene_id=scene_id,
        revision_number=rev.revision_number,
        manifest=json.loads(rev.manifest_json),
        created_at=rev.created_at,
    )

@router.delete("/{scene_id}", status_code=204)
def delete_scene(
    scene_id: str,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
):
    """Delete an owned Scene and clean up any bindings/deployments/grants referencing it."""
    from fastapi import Response
    from ..models import AssetGrant, PreviewTicket, RegionBinding, RezzerScenePreset, SceneDeployment

    scene = _get_owned_scene(db, scene_id, owner_id)
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")

    rev_ids = [r[0] for r in db.query(SceneRevision.id).filter(SceneRevision.scene_id == scene_id).all()]
    candidate_digests: set[str] = {
        row[0] for row in db.query(Asset.sha256).filter(Asset.scene_id == scene_id).all() if row[0]
    }
    if rev_ids:
        candidate_digests.update(
            row[0] for row in db.query(RevisionAsset.sha256).filter(RevisionAsset.revision_id.in_(rev_ids)).all() if row[0]
        )

    db.query(RezzerScenePreset).filter(RezzerScenePreset.inrealm_scene_id == scene_id).delete(synchronize_session=False)
    db.query(RegionBinding).filter(RegionBinding.scene_id == scene_id).delete(synchronize_session=False)
    db.query(SceneDeployment).filter(SceneDeployment.scene_id == scene_id).delete(synchronize_session=False)
    db.query(SceneAvatarGrant).filter(SceneAvatarGrant.scene_id == scene_id).delete(synchronize_session=False)
    db.query(PreviewTicket).filter(PreviewTicket.scene_id == scene_id).delete(synchronize_session=False)
    db.query(AssetGrant).filter(AssetGrant.scene_id == scene_id).delete(synchronize_session=False)
    if rev_ids:
        db.query(RevisionAsset).filter(RevisionAsset.revision_id.in_(rev_ids)).delete(synchronize_session=False)
    db.query(SceneRevision).filter(SceneRevision.scene_id == scene_id).delete(synchronize_session=False)
    db.query(Asset).filter(Asset.scene_id == scene_id).delete(synchronize_session=False)
    db.delete(scene)
    db.commit()

    # Delete this scene's dedicated GLB/asset folder and any unreferenced blobs
    try:
        storage.delete_scene_storage(scene_id)
        for sha in candidate_digests:
            still_asset = db.query(Asset.id).filter(Asset.sha256 == sha).first() is not None
            still_rev = db.query(RevisionAsset.id).filter(RevisionAsset.sha256 == sha).first() is not None
            if not still_asset and not still_rev:
                storage.delete_blob(sha)
    except Exception:
        pass
    return Response(status_code=204)

@router.post("/{scene_id}/glb", response_model=RevisionOut, status_code=201)
async def upload_glb_and_create_revision(
    scene_id: str,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
    file: UploadFile = File(...),
) -> RevisionOut:
    """Upload a self-contained GLB 2.0 scene source file and immediately create a new immutable Revision."""
    scene = _get_owned_scene(db, scene_id, owner_id)
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")

    asset_path = "assets/models/scene.glb"
    data = await file.read(MAX_ASSET_BYTES + 1)
    if len(data) > MAX_ASSET_BYTES:
        raise HTTPException(status_code=413, detail=f"GLB exceeds {MAX_ASSET_BYTES} byte limit")

    try:
        from packages.scene_pack.inrealm_scene_pack import (
            ScenePackError,
            validate_asset_bytes,
            validate_manifest,
        )
    except ImportError as exc:
        raise HTTPException(status_code=503, detail="Scene Pack validator is unavailable") from exc

    try:
        validate_asset_bytes(asset_path, data)
    except ScenePackError as exc:
        raise HTTPException(status_code=422, detail=f"Invalid GLB 2.0 payload: {exc}") from exc

    media = "model/gltf-binary"
    digest = storage.sha256_bytes(data)
    intent_id = new_opaque_id("upload_")
    intent = build_upload_intent(
        intent_id=intent_id,
        sha256=digest,
        owner_id=owner_id,
        scene_id=scene_id,
        asset_path=asset_path,
        size_bytes=len(data),
        media_type=media,
    )

    with digest_lock(digest):
        db.add(intent)
        db.commit()
        try:
            register_asset(
                db,
                owner_id=owner_id,
                scene_id=scene_id,
                asset_path=asset_path,
                sha256=digest,
                size_bytes=len(data),
                media_type=media,
            )
            stored_digest = storage.put_bytes(data)
            if stored_digest != digest:
                raise RuntimeError("Storage digest mismatch for GLB upload")
            if not transition_upload_intent(
                db, intent_id=intent_id, expected_state="pending", next_state="stored"
            ):
                raise RuntimeError("Upload intent state conflict")

            previous_rev = scene.current_revision
            next_rev = previous_rev + 1
            now = datetime.now(timezone.utc)
            now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
            created_iso = scene.created_at.strftime("%Y-%m-%dT%H:%M:%SZ")

            manifest = {
                "format": "inrealm-scene-pack",
                "formatVersion": 1,
                "scene": {
                    "id": scene_id,
                    "title": scene.title,
                    "createdAt": created_iso,
                    "updatedAt": now_iso,
                },
                "content": {
                    "models": [
                        {
                            "id": "main_scene",
                            "name": scene.title,
                            "asset": asset_path,
                            "position": [0, 0, 0],
                            "rotation": [0, 0, 0, 1],
                            "scale": [1, 1, 1],
                        }
                    ]
                },
            }
            validate_manifest(manifest)

            claimed = db.execute(
                update(Scene)
                .where(
                    Scene.id == scene_id,
                    Scene.owner_id == owner_id,
                    Scene.current_revision == previous_rev,
                )
                .values(current_revision=next_rev, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            if claimed.rowcount != 1:
                raise HTTPException(status_code=409, detail="Scene revision changed; reload and retry")

            rev = SceneRevision(
                scene_id=scene_id,
                revision_number=next_rev,
                manifest_json=json.dumps(manifest, ensure_ascii=False),
            )
            db.add(rev)
            db.flush()
            db.add(
                RevisionAsset(
                    revision_id=rev.id,
                    asset_path=asset_path,
                    sha256=digest,
                    size_bytes=len(data),
                    media_type=media,
                )
            )
            db.commit()

            if not transition_upload_intent(
                db, intent_id=intent_id, expected_state="stored", next_state="committed"
            ):
                raise RuntimeError("Upload intent finalization conflict")
            db.commit()
            db.refresh(rev)
            return RevisionOut(
                scene_id=scene_id,
                revision_number=next_rev,
                manifest=manifest,
                created_at=rev.created_at,
            )
        except Exception:
            db.rollback()
            try:
                if transition_upload_intent(
                    db, intent_id=intent_id, expected_state="pending", next_state="failed"
                ):
                    db.commit()
            except Exception:
                db.rollback()
            raise

@router.post("/{scene_id}/terrain-water", response_model=RevisionOut, status_code=201)
async def upload_terrain_and_water_revision(
    scene_id: str,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
    heightmap: UploadFile = File(...),
    splatmap: UploadFile | None = File(default=None),
    size_x: float = 128.0,
    size_y: float = 128.0,
    min_height: float = -4.0,
    max_height: float = 28.0,
    water_level: float = 0.0,
    wave_amplitude: float = 0.15,
    weather: str = "clear",
    weather_intensity: float = 0.0,
) -> RevisionOut:
    """Upload a heightmap (and optional RGB Sand/Grass/Rock splatmap) + water config to create a Scene Pack v2 Revision."""
    scene = _get_owned_scene(db, scene_id, owner_id)
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")

    hm_data = await heightmap.read(MAX_ASSET_BYTES + 1)
    if len(hm_data) > MAX_ASSET_BYTES or not hm_data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise HTTPException(status_code=422, detail="Heightmap must be a valid PNG file within size limits")

    water_cfg = {
        "localWaterLevelMeters": water_level,
        "sizeMeters": [size_x, size_y],
        "shallowColor": [0.18, 0.72, 0.76, 0.65],
        "deepColor": [0.03, 0.19, 0.36, 0.92],
        "waveAmplitude": wave_amplitude,
        "waveFrequency": 1.5,
        "flowDirection": [1.0, 0.3],
    }
    water_bytes = (json.dumps(water_cfg, indent=2) + "\n").encode("utf-8")

    files_to_store: list[tuple[str, bytes, str]] = [
        ("terrain/heightmap.png", hm_data, "image/png"),
        ("water/water.json", water_bytes, "application/json"),
    ]

    if splatmap is not None and splatmap.filename:
        sm_data = await splatmap.read(MAX_ASSET_BYTES + 1)
        if len(sm_data) > MAX_ASSET_BYTES or not sm_data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise HTTPException(status_code=422, detail="Splatmap must be a valid PNG file within size limits")
        files_to_store.append(("terrain/splatmap.png", sm_data, "image/png"))

    digests = {storage.sha256_bytes(b) for _, b, _ in files_to_store}
    with digest_locks(digests):
        intents: list[tuple[str, str]] = []
        for path, data, media in files_to_store:
            d = storage.sha256_bytes(data)
            iid = new_opaque_id("upload_")
            db.add(
                build_upload_intent(
                    intent_id=iid,
                    sha256=d,
                    owner_id=owner_id,
                    scene_id=scene_id,
                    asset_path=path,
                    size_bytes=len(data),
                    media_type=media,
                )
            )
            intents.append((iid, d))
        db.commit()

        try:
            for path, data, media in files_to_store:
                d = storage.sha256_bytes(data)
                register_asset(
                    db,
                    owner_id=owner_id,
                    scene_id=scene_id,
                    asset_path=path,
                    sha256=d,
                    size_bytes=len(data),
                    media_type=media,
                )
                if storage.put_bytes(data) != d:
                    raise RuntimeError("Storage digest mismatch")

            previous_rev = scene.current_revision
            next_rev = previous_rev + 1
            now = datetime.now(timezone.utc)

            manifest: dict = {
                "format": "inrealm-scene-pack",
                "formatVersion": 2,
                "scene": {"id": scene_id, "title": scene.title},
                "environment": {
                    "useSlNativeSky": True,
                    "useSlNativeLighting": True,
                    "weather": weather if weather in {"clear", "overcast", "light-rain", "heavy-rain", "snow"} else "clear",
                    "weatherIntensity": max(0.0, min(1.0, float(weather_intensity))),
                },
                "terrain": {
                    "heightmap": "terrain/heightmap.png",
                    "sizeMeters": [size_x, size_y],
                    "heightRangeMeters": [min_height, max_height],
                    "skirtDepthMeters": 8.0,
                    "materials": {
                        "sand": {"roughness": 0.88},
                        "grass": {"roughness": 0.82},
                        "rock": {"roughness": 0.92},
                    },
                    "enableLocalCollision": False,
                },
                "water": "water/water.json",
            }
            if len(files_to_store) == 3:
                manifest["terrain"]["splatmap"] = "terrain/splatmap.png"

            claimed = db.execute(
                update(Scene)
                .where(
                    Scene.id == scene_id,
                    Scene.owner_id == owner_id,
                    Scene.current_revision == previous_rev,
                )
                .values(current_revision=next_rev, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            if claimed.rowcount != 1:
                raise HTTPException(status_code=409, detail="Scene revision changed; reload and retry")

            rev = SceneRevision(
                scene_id=scene_id,
                revision_number=next_rev,
                manifest_json=json.dumps(manifest, ensure_ascii=False),
            )
            db.add(rev)
            db.flush()

            for path, data, media in files_to_store:
                db.add(
                    RevisionAsset(
                        revision_id=rev.id,
                        asset_path=path,
                        sha256=storage.sha256_bytes(data),
                        size_bytes=len(data),
                        media_type=media,
                    )
                )

            for iid, _ in intents:
                transition_upload_intent(db, intent_id=iid, expected_state="pending", next_state="stored")
            db.commit()

            for iid, _ in intents:
                transition_upload_intent(db, intent_id=iid, expected_state="stored", next_state="committed")
            db.commit()
            db.refresh(rev)
            return RevisionOut(
                scene_id=scene_id,
                revision_number=next_rev,
                manifest=manifest,
                created_at=rev.created_at,
            )
        except Exception:
            db.rollback()
            for iid, _ in intents:
                try:
                    if transition_upload_intent(db, intent_id=iid, expected_state="pending", next_state="failed"):
                        db.commit()
                except Exception:
                    db.rollback()
            raise
