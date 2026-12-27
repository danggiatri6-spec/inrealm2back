"""Scene authoring, revisions, and asset upload."""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from sqlalchemy import update
from sqlalchemy.orm import Session

from ..config import MAX_ASSET_BYTES
from ..database import get_db
from ..models import Asset, RevisionAsset, Scene, SceneAvatarGrant, SceneRevision
from ..schemas import AssetIntegrityAuditIn, AssetIntegrityAuditOut, AssetIntegrityAuditItem, AssetRepairOut, BaseSceneCreateRequest, RevisionCompareOut, RevisionCreate, RevisionOut, SceneAssetInventoryOut, SceneAssetOut, SceneCreate, SceneOut, SceneUpdate
from ..security import new_opaque_id, require_owner
from .owners import require_provisioning_key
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


@router.get("", response_model=list[SceneOut])
def list_scenes(
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> list[SceneOut]:
    rows = db.query(Scene).filter(Scene.owner_id == owner_id).order_by(Scene.updated_at.desc()).all()
    return [_scene_out(s) for s in rows]


@router.get("/{scene_id}", response_model=SceneOut)
def get_scene(
    scene_id: str,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> SceneOut:
    scene = db.query(Scene).filter(Scene.id == scene_id, Scene.owner_id == owner_id).one_or_none()
    if not scene:
        raise HTTPException(status_code=404, detail="Scene not found")
    return _scene_out(scene)


@router.post("/{scene_id}/submit-review", response_model=SceneOut)
def submit_scene_for_review(
    scene_id: str,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> SceneOut:
    scene = db.query(Scene).filter(Scene.id == scene_id, Scene.owner_id == owner_id).one_or_none()
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")
    if scene.current_revision < 1:
        raise HTTPException(status_code=409, detail="A scene revision is required before review submission")
    if scene.status == "published":
        raise HTTPException(status_code=409, detail="Create a new revision before requesting another review")
    scene.status = "pending_review"
    scene.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(scene)
    return _scene_out(scene)


@router.get("/admin/pending-review", response_model=list[SceneOut])
def list_scenes_pending_review(
    _: None = Depends(require_provisioning_key),
    db: Session = Depends(get_db),
) -> list[SceneOut]:
    rows = (
        db.query(Scene)
        .filter(Scene.status == "pending_review")
        .order_by(Scene.updated_at.asc())
        .all()
    )
    return [_scene_out(scene) for scene in rows]


@router.post("/admin/{scene_id}/approve", response_model=SceneOut)
def approve_scene_review(
    scene_id: str,
    _: None = Depends(require_provisioning_key),
    db: Session = Depends(get_db),
) -> SceneOut:
    scene = db.query(Scene).filter(Scene.id == scene_id).one_or_none()
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")
    if scene.status != "pending_review" or scene.current_revision < 1:
        raise HTTPException(status_code=409, detail="Only a scene pending review with a revision can be approved")
    scene.status = "published"
    scene.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(scene)
    return _scene_out(scene)


@router.patch("/{scene_id}", response_model=SceneOut)
def update_scene(
    scene_id: str,
    body: SceneUpdate,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> SceneOut:
    scene = db.query(Scene).filter(Scene.id == scene_id, Scene.owner_id == owner_id).one_or_none()
    if not scene:
        raise HTTPException(status_code=404, detail="Scene not found")
    if body.title is not None:
        scene.title = body.title.strip()
    if body.description is not None:
        scene.description = body.description
    if body.visibility is not None:
        scene.visibility = body.visibility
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
    scene = db.query(Scene).filter(Scene.id == scene_id, Scene.owner_id == owner_id).one_or_none()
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
    scene = db.query(Scene).filter(Scene.id == scene_id, Scene.owner_id == owner_id).one_or_none()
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
    scene = db.query(Scene).filter(Scene.id == scene_id, Scene.owner_id == owner_id).one_or_none()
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
    scene = db.query(Scene).filter(Scene.id == scene_id, Scene.owner_id == owner_id).one_or_none()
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
            from packages.scene_pack.inrealm_scene_pack import validate_manifest

            manifest = json.loads(current_revision.manifest_json)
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
    scene = db.query(Scene).filter(Scene.id == scene_id, Scene.owner_id == owner_id).one_or_none()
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
    scene = db.query(Scene).filter(Scene.id == scene_id, Scene.owner_id == owner_id).one_or_none()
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
    scene = db.query(Scene).filter(Scene.id == scene_id, Scene.owner_id == owner_id).one_or_none()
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
    scene = db.query(Scene).filter(Scene.id == scene_id, Scene.owner_id == owner_id).one_or_none()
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
            .values(
                current_revision=next_rev,
                updated_at=now,
                status="pending_review",
            )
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
    scene = db.query(Scene).filter(Scene.id == scene_id, Scene.owner_id == owner_id).one_or_none()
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
    scene = db.query(Scene).filter(Scene.id == scene_id, Scene.owner_id == owner_id).one_or_none()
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
            .values(
                current_revision=next_rev,
                updated_at=now,
                status="pending_review",
            )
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
    scene = db.query(Scene).filter(Scene.id == scene_id, Scene.owner_id == owner_id).one_or_none()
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
    scene = db.query(Scene).filter(Scene.id == scene_id, Scene.owner_id == owner_id).one_or_none()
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
    """Delete an owned draft/unreferenced Scene. Blocks deletion if enabled RegionBindings still point to it."""
    from fastapi import Response
    from ..models import RegionBinding, SceneDeployment

    scene = db.query(Scene).filter(Scene.id == scene_id, Scene.owner_id == owner_id).one_or_none()
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")

    active_bindings = (
        db.query(RegionBinding)
        .filter(RegionBinding.scene_id == scene_id, RegionBinding.enabled.is_(True))
        .count()
    )
    if active_bindings > 0:
        raise HTTPException(
            status_code=409,
            detail="Disable or delete active Region Bindings before deleting this Scene",
        )

    db.query(SceneDeployment).filter(SceneDeployment.scene_id == scene_id).delete(synchronize_session=False)
    db.delete(scene)
    db.commit()
    return Response(status_code=204)

_BASE_SKY_PRESETS: dict[str, dict[str, Any]] = {
    "sky1": {
        "sun": 0.66,
        "sun_azim": 38.0,
        "cloud": 0.68,
        "stars": 0.30,
        "aurora": 0.0,
        "weather_mode": 0,
        "zenith_rgb": [0.08, 0.26, 0.58],
        "horizon_rgb": [0.42, 0.62, 0.78],
        "sun_rgb": [1.0, 0.95, 0.86],
    },
    "sky2": {
        "sun": 0.20,
        "sun_azim": 25.0,
        "cloud": 0.72,
        "stars": 0.40,
        "aurora": 0.0,
        "weather_mode": 0,
        "zenith_rgb": [0.14, 0.30, 0.62],
        "horizon_rgb": [0.86, 0.64, 0.50],
        "sun_rgb": [1.0, 0.82, 0.62],
    },
    "sky3": {
        "sun": 0.06,
        "sun_azim": 140.0,
        "cloud": 0.80,
        "stars": 0.85,
        "aurora": 0.0,
        "weather_mode": 0,
        "zenith_rgb": [0.12, 0.18, 0.42],
        "horizon_rgb": [0.84, 0.44, 0.28],
        "sun_rgb": [1.0, 0.62, 0.34],
    },
    "sky4": {
        "sun": -0.24,
        "sun_azim": 48.0,
        "cloud": 0.28,
        "stars": 1.45,
        "aurora": 1.05,
        "weather_mode": 0,
        "zenith_rgb": [0.015, 0.030, 0.095],
        "horizon_rgb": [0.055, 0.095, 0.180],
        "sun_rgb": [0.72, 0.80, 0.94],
    },
}

_GROUND_BIOME_MAP: dict[str, int] = {
    "ocean": 0,
    "swiss_meadow": 4,
    "swiss_alpine": 5,
    "snow_alpine": 6,
    "snow": 6,
    "stream_valley": 7,
    "desert_dunes": 8,
    "desert": 8,
    "autumn_plains": 9,
    "forest_glade": 10,
}


def _build_base_env_settings(ground_type: str, sky_preset: str) -> dict[str, Any]:
    sky_cfg = dict(_BASE_SKY_PRESETS.get(sky_preset, _BASE_SKY_PRESETS["sky1"]))
    return {
        **sky_cfg,
        "ground_biome": _GROUND_BIOME_MAP.get(ground_type, 0),
        "grass_height": 0.44,
        "grass_wind": 1.0,
        "flowers": 0.40,
        "slope": 1.0,
    }


def _safe_model_slug(filename: str | None, fallback_idx: int) -> str:
    raw = (filename or "").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    stem = raw[:-4] if raw.lower().endswith(".glb") else raw
    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_")[:48]
    return slug or f"mesh_{fallback_idx}"


@router.post("/{scene_id}/base-scene", response_model=RevisionOut, status_code=201)
def create_base_scene_revision(
    scene_id: str,
    body: BaseSceneCreateRequest,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> RevisionOut:
    """Create a Base Scene revision from Ground (8 biomes) + Sky preset (no GLB required)."""
    scene = db.query(Scene).filter(Scene.id == scene_id, Scene.owner_id == owner_id).one_or_none()
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")

    try:
        from packages.scene_pack.inrealm_scene_pack import validate_manifest
    except ImportError as exc:
        raise HTTPException(status_code=503, detail="Scene Pack validator is unavailable") from exc

    previous_rev = scene.current_revision
    next_rev = previous_rev + 1
    now = datetime.now(timezone.utc)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    created_iso = scene.created_at.strftime("%Y-%m-%dT%H:%M:%SZ")

    core_manifest: dict[str, Any] = {
        "format": "inrealm-scene-pack",
        "formatVersion": 1,
        "scene": {
            "id": scene_id,
            "title": scene.title,
            "createdAt": created_iso,
            "updatedAt": now_iso,
        },
        "content": {
            "models": [],
        },
    }
    validate_manifest(core_manifest)

    manifest = dict(core_manifest)
    manifest["scene_kind"] = "base"
    manifest["ground_type"] = body.ground_type
    manifest["ocean_enabled"] = (body.ground_type == "ocean")
    manifest["sky_preset"] = body.sky_preset
    manifest["env_settings"] = _build_base_env_settings(body.ground_type, body.sky_preset)

    update_vals: dict[str, Any] = {"current_revision": next_rev, "updated_at": now}
    if body.publish_now:
        update_vals["status"] = "published"

    claimed = db.execute(
        update(Scene)
        .where(
            Scene.id == scene_id,
            Scene.owner_id == owner_id,
            Scene.current_revision == previous_rev,
        )
        .values(**update_vals)
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        db.rollback()
        raise HTTPException(status_code=409, detail="Scene revision changed; reload and retry")

    rev = SceneRevision(
        scene_id=scene_id,
        revision_number=next_rev,
        manifest_json=json.dumps(manifest, ensure_ascii=False),
    )
    db.add(rev)
    db.commit()
    db.refresh(rev)
    return RevisionOut(
        scene_id=scene_id,
        revision_number=next_rev,
        manifest=manifest,
        created_at=rev.created_at,
    )


@router.post("/{scene_id}/compose", response_model=RevisionOut, status_code=201)
async def compose_full_scene_revision(
    scene_id: str,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
    files: list[UploadFile] = File(default=[]),
    base_scene_id: str = Form(default=""),
    ground_type: str = Form(default=""),
    sky_preset: str = Form(default=""),
    keep_existing_models: bool = Form(default=True),
    publish_now: bool = Form(default=False),
) -> RevisionOut:
    """Compose a Full Scene F from Base Scene A (or ground+sky preset) + multiple GLB meshes (B, C, D...)."""
    scene = db.query(Scene).filter(Scene.id == scene_id, Scene.owner_id == owner_id).one_or_none()
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")

    try:
        from packages.scene_pack.inrealm_scene_pack import (
            ScenePackError,
            validate_asset_bytes,
            validate_manifest,
        )
    except ImportError as exc:
        raise HTTPException(status_code=503, detail="Scene Pack validator is unavailable") from exc

    # 1. Resolve Base Scene A ground/sky/env_settings
    resolved_ground = ground_type.strip().lower()
    resolved_sky = sky_preset.strip().lower() or "sky1"
    resolved_env: dict[str, Any] | None = None
    resolved_audio: str | None = None

    if base_scene_id.strip():
        base_scene = db.query(Scene).filter(Scene.id == base_scene_id.strip(), Scene.owner_id == owner_id).one_or_none()
        if base_scene is None or base_scene.current_revision < 1:
            raise HTTPException(status_code=404, detail="Base scene not found or has no revision")
        base_rev = (
            db.query(SceneRevision)
            .filter(
                SceneRevision.scene_id == base_scene.id,
                SceneRevision.revision_number == base_scene.current_revision,
            )
            .one_or_none()
        )
        if base_rev is not None:
            base_man = json.loads(base_rev.manifest_json or "{}")
            resolved_ground = resolved_ground or str(base_man.get("ground_type") or "ocean")
            resolved_sky = sky_preset.strip().lower() or str(base_man.get("sky_preset") or "sky1")
            if isinstance(base_man.get("env_settings"), dict):
                resolved_env = dict(base_man["env_settings"])
            if isinstance(base_man.get("audio_stream_url"), str):
                resolved_audio = base_man["audio_stream_url"]

    # 2. Optionally preserve existing models & assets on target scene F
    previous_rev = scene.current_revision
    existing_models: list[dict[str, Any]] = []
    asset_links_to_write: dict[str, tuple[str, int, str]] = {}
    if previous_rev >= 1:
        prev_row = (
            db.query(SceneRevision)
            .filter(
                SceneRevision.scene_id == scene_id,
                SceneRevision.revision_number == previous_rev,
            )
            .one_or_none()
        )
        if prev_row is not None:
            prev_man = json.loads(prev_row.manifest_json or "{}")
            if not resolved_ground:
                resolved_ground = str(prev_man.get("ground_type") or "ocean")
            if resolved_env is None and isinstance(prev_man.get("env_settings"), dict):
                resolved_env = dict(prev_man["env_settings"])
            if resolved_audio is None and isinstance(prev_man.get("audio_stream_url"), str):
                resolved_audio = prev_man["audio_stream_url"]
            if keep_existing_models:
                prev_models = ((prev_man.get("content") or {}).get("models") or [])
                if isinstance(prev_models, list):
                    existing_models = [dict(m) for m in prev_models if isinstance(m, dict)]
                for lk in db.query(RevisionAsset).filter(RevisionAsset.revision_id == prev_row.id).all():
                    asset_links_to_write[lk.asset_path] = (lk.sha256, lk.size_bytes, lk.media_type)

    if not resolved_ground:
        resolved_ground = "ocean"
    if resolved_env is None:
        resolved_env = _build_base_env_settings(resolved_ground, resolved_sky)
    else:
        resolved_env["ground_biome"] = _GROUND_BIOME_MAP.get(resolved_ground, 0)

    # 3. Validate & store all uploaded GLB meshes (B, C, D...)
    used_ids = {str(m.get("id")) for m in existing_models if m.get("id")}
    used_paths = set(asset_links_to_write.keys())
    new_models: list[dict[str, Any]] = list(existing_models)
    media = "model/gltf-binary"

    for idx, up_file in enumerate(files, start=1):
        data = await up_file.read(MAX_ASSET_BYTES + 1)
        if not data:
            continue
        if len(data) > MAX_ASSET_BYTES:
            raise HTTPException(status_code=413, detail=f"GLB {up_file.filename} exceeds {MAX_ASSET_BYTES} byte limit")

        slug = _safe_model_slug(up_file.filename, len(new_models) + 1)
        asset_path = f"assets/models/{slug}.glb"
        suffix = 2
        while asset_path in used_paths:
            asset_path = f"assets/models/{slug}_{suffix}.glb"
            suffix += 1
        used_paths.add(asset_path)

        model_id = slug
        id_suffix = 2
        while model_id in used_ids:
            model_id = f"{slug}_{id_suffix}"
            id_suffix += 1
        used_ids.add(model_id)

        try:
            validate_asset_bytes(asset_path, data)
        except ScenePackError as exc:
            raise HTTPException(status_code=422, detail=f"Invalid GLB 2.0 payload ({up_file.filename}): {exc}") from exc

        digest = storage.sha256_bytes(data)
        with digest_lock(digest):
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
                raise RuntimeError(f"Storage digest mismatch for {up_file.filename}")

        asset_links_to_write[asset_path] = (digest, len(data), media)
        new_models.append(
            {
                "id": model_id,
                "name": (up_file.filename or model_id),
                "asset": asset_path,
                "position": [0, 0, 0],
                "rotation": [0, 0, 0, 1],
                "scale": [1, 1, 1],
            }
        )

    # 4. Build and commit composed Full Scene revision
    next_rev = previous_rev + 1
    now = datetime.now(timezone.utc)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    created_iso = scene.created_at.strftime("%Y-%m-%dT%H:%M:%SZ")

    core_manifest: dict[str, Any] = {
        "format": "inrealm-scene-pack",
        "formatVersion": 1,
        "scene": {
            "id": scene_id,
            "title": scene.title,
            "createdAt": created_iso,
            "updatedAt": now_iso,
        },
        "content": {
            "models": new_models,
        },
    }
    validate_manifest(core_manifest)

    manifest = dict(core_manifest)
    manifest["scene_kind"] = "full" if new_models else "base"
    if base_scene_id.strip():
        manifest["base_scene_id"] = base_scene_id.strip()
    manifest["ground_type"] = resolved_ground
    manifest["ocean_enabled"] = (resolved_ground == "ocean")
    manifest["sky_preset"] = resolved_sky
    manifest["env_settings"] = resolved_env
    if resolved_audio:
        manifest["audio_stream_url"] = resolved_audio

    update_vals: dict[str, Any] = {"current_revision": next_rev, "updated_at": now}
    if publish_now:
        update_vals["status"] = "published"

    claimed = db.execute(
        update(Scene)
        .where(
            Scene.id == scene_id,
            Scene.owner_id == owner_id,
            Scene.current_revision == previous_rev,
        )
        .values(**update_vals)
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        db.rollback()
        raise HTTPException(status_code=409, detail="Scene revision changed; reload and retry")

    rev = SceneRevision(
        scene_id=scene_id,
        revision_number=next_rev,
        manifest_json=json.dumps(manifest, ensure_ascii=False),
    )
    db.add(rev)
    db.flush()
    for a_path, (sha, sz, mtype) in asset_links_to_write.items():
        db.add(
            RevisionAsset(
                revision_id=rev.id,
                asset_path=a_path,
                sha256=sha,
                size_bytes=sz,
                media_type=mtype,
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


@router.post("/{scene_id}/glb", response_model=RevisionOut, status_code=201)
async def upload_glb_and_create_revision(
    scene_id: str,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
    file: UploadFile = File(...),
) -> RevisionOut:
    """Upload a self-contained GLB 2.0 scene source file and immediately create a new immutable Revision."""
    scene = db.query(Scene).filter(Scene.id == scene_id, Scene.owner_id == owner_id).one_or_none()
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

            if previous_rev >= 1:
                prev_row = (
                    db.query(SceneRevision)
                    .filter(
                        SceneRevision.scene_id == scene_id,
                        SceneRevision.revision_number == previous_rev,
                    )
                    .one_or_none()
                )
                if prev_row is not None:
                    prev_man = json.loads(prev_row.manifest_json or "{}")
                    for key in ("ground_type", "ocean_enabled", "sky_preset", "env_settings", "audio_stream_url", "base_scene_id"):
                        if key in prev_man:
                            manifest[key] = prev_man[key]
            manifest["scene_kind"] = "full"

            claimed = db.execute(
                update(Scene)
                .where(
                    Scene.id == scene_id,
                    Scene.owner_id == owner_id,
                    Scene.current_revision == previous_rev,
                )
                .values(
                    current_revision=next_rev,
                    updated_at=now,
                    status="pending_review",
                )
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
    scene = db.query(Scene).filter(Scene.id == scene_id, Scene.owner_id == owner_id).one_or_none()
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
                .values(
                    current_revision=next_rev,
                    updated_at=now,
                    status="pending_review",
                )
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
