"""Authenticated scene import bridge from Imago Creator to InRealm Cloud."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from datetime import datetime, timezone
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, UploadFile
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import storage
from ..config import IMAGO_BRIDGE_SECRET, MAX_ASSET_BYTES
from ..database import get_db
from ..models import (
    ImagoBridgeTokenUse,
    RevisionAsset,
    Scene,
    SceneRevision,
)
from ..security import new_opaque_id
from ..services.asset_quota import register_asset
from ..services.digest_lock import digest_lock
from ..services.upload_intents import build_upload_intent, transition_upload_intent

router = APIRouter(prefix="/api/v1/integrations/imago", tags=["Imago scene bridge"])

ASSET_PATH = "objects/scene.glb"
MAX_METADATA_BYTES = 1_048_576


@dataclass(frozen=True)
class ImagoExportIdentity:
    user_id: str
    role: str
    source_scene_id: str
    source_owner_id: str
    token_id: str
    scopes: frozenset[str]


def _decode_claims(authorization: str | None) -> dict[str, Any]:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing Imago export token")
    token = authorization[7:].strip()
    parts = token.split(".")
    if len(parts) != 2 or not IMAGO_BRIDGE_SECRET:
        raise HTTPException(status_code=401, detail="Invalid Imago export token")
    encoded, supplied_signature = parts
    mac = hmac.new(IMAGO_BRIDGE_SECRET.encode("utf-8"), encoded.encode("ascii"), hashlib.sha256)
    expected_signature = base64.urlsafe_b64encode(mac.digest()).rstrip(b"=").decode("ascii")
    if not hmac.compare_digest(expected_signature, supplied_signature):
        raise HTTPException(status_code=401, detail="Invalid Imago export token signature")
    try:
        padded = encoded + "=" * (-len(encoded) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(status_code=401, detail="Malformed Imago export token") from None
    now = int(time.time())
    if (
        not isinstance(claims, dict)
        or claims.get("iss") != "imago"
        or claims.get("aud") != "inrealm-scene-bridge"
        or claims.get("role") not in {"creator", "admin"}
        or not isinstance(claims.get("scope"), list)
        or not any(scope in {"scene:read", "scene:write"} for scope in claims["scope"])
        or not isinstance(claims.get("iat"), int)
        or not isinstance(claims.get("exp"), int)
        or claims["iat"] > now + 30
        or claims["iat"] < now - 180
        or claims["exp"] <= now
        or claims["exp"] - claims["iat"] > 120
        or not isinstance(claims.get("sub"), str)
        or not claims["sub"]
        or not isinstance(claims.get("source_scene_id"), str)
        or not claims["source_scene_id"]
        or not isinstance(claims.get("source_owner_id"), str)
        or not claims["source_owner_id"]
        or not isinstance(claims.get("jti"), str)
        or not claims["jti"]
    ):
        raise HTTPException(status_code=401, detail="Expired or insufficient Imago export token")
    return claims


def require_imago_export_identity(
    authorization: Annotated[str | None, Header()] = None,
    db: Session = Depends(get_db),
) -> ImagoExportIdentity:
    claims = _decode_claims(authorization)
    used = ImagoBridgeTokenUse(
        token_id=claims["jti"],
        imago_user_id=claims["sub"],
        source_scene_id=claims["source_scene_id"],
    )
    db.add(used)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=401, detail="Imago export token has already been used") from None
    return ImagoExportIdentity(
        user_id=claims["sub"],
        role=claims["role"],
        source_scene_id=claims["source_scene_id"],
        source_owner_id=claims["source_owner_id"],
        token_id=claims["jti"],
        scopes=frozenset(claims["scope"]),
    )


@router.get("/scenes")
def list_imago_scenes(
    identity: ImagoExportIdentity = Depends(require_imago_export_identity),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    if "scene:read" not in identity.scopes:
        raise HTTPException(status_code=403, detail="Scene read scope required")
    query = db.query(Scene).filter(Scene.owner_id.like("imago:%"))
    if identity.source_owner_id != "*":
        query = query.filter(Scene.owner_id == f"imago:{identity.source_owner_id}")
    rows = query.order_by(Scene.updated_at.desc()).limit(500).all()
    return {
        "scenes": [
            {
                "id": row.id,
                "ownerId": row.owner_id,
                "title": row.title,
                "description": row.description,
                "visibility": row.visibility,
                "status": row.status,
                "currentRevision": row.current_revision,
                "sourceSceneId": row.source_scene_id,
                "updatedAt": row.updated_at.isoformat() if row.updated_at else None,
            }
            for row in rows
        ],
        "count": len(rows),
    }


def _scene_pack_manifest(
    scene_id: str,
    title: str,
    source_scene_id: str,
    source_revision: str,
    source_manifest: dict[str, Any],
) -> dict[str, Any]:
    environment: dict[str, Any] = {}
    for key in ("skyColor", "fogColor", "ambientIntensity", "spawnPoint", "cameraTarget", "bounds"):
        if key in source_manifest:
            environment[key] = source_manifest[key]
    manifest: dict[str, Any] = {
        "format": "inrealm-scene-pack",
        "formatVersion": 2,
        "scene": {
            "id": scene_id,
            "title": title,
            "sourceSceneId": f"imago:{source_scene_id}",
        },
        "environment": environment,
        "objects": {"optionalGlb": ASSET_PATH},
        # Preserve the complete editor document, including water and primitive
        # definitions that are not yet represented by the native Viewer GLB layer.
        "imago": {
            "sourceSceneId": source_scene_id,
            "sourceRevision": source_revision,
            "sourceManifest": source_manifest,
        },
    }
    return manifest


@router.post("/scenes", status_code=201)
async def save_imago_scene(
    metadata_json: Annotated[str, Form()],
    file: Annotated[UploadFile, File()],
    identity: ImagoExportIdentity = Depends(require_imago_export_identity),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    if "scene:write" not in identity.scopes:
        raise HTTPException(status_code=403, detail="Scene write scope required")
    if len(metadata_json.encode("utf-8")) > MAX_METADATA_BYTES:
        raise HTTPException(status_code=413, detail="Imago scene metadata exceeds 1 MiB")
    try:
        metadata = json.loads(metadata_json)
    except json.JSONDecodeError:
        raise HTTPException(status_code=422, detail="metadata_json must be valid JSON") from None
    if not isinstance(metadata, dict):
        raise HTTPException(status_code=422, detail="Scene metadata must be an object")

    source_scene_id = str(metadata.get("sourceSceneId") or "").strip()
    if source_scene_id != identity.source_scene_id:
        raise HTTPException(status_code=403, detail="Export token is not scoped to this Imago scene")
    title = str(metadata.get("title") or "").strip()
    description = str(metadata.get("description") or "")
    visibility = str(metadata.get("visibility") or "private").strip()
    source_revision = str(metadata.get("sourceRevision") or "current")[:128]
    source_manifest = metadata.get("sceneManifest")
    if not title or len(title) > 160:
        raise HTTPException(status_code=422, detail="Scene title must be 1-160 characters")
    if len(description) > 4000:
        raise HTTPException(status_code=422, detail="Scene description exceeds 4000 characters")
    if visibility not in {"private", "unlisted", "public"}:
        raise HTTPException(status_code=422, detail="Invalid scene visibility")
    if not isinstance(source_manifest, dict):
        raise HTTPException(status_code=422, detail="sceneManifest must be an object")

    data = await file.read(MAX_ASSET_BYTES + 1)
    if len(data) > MAX_ASSET_BYTES:
        raise HTTPException(status_code=413, detail=f"Scene GLB exceeds {MAX_ASSET_BYTES} byte limit")
    from packages.scene_pack.inrealm_scene_pack import (
        ScenePackError,
        validate_asset_bytes,
        validate_v2_scene_manifest,
    )
    try:
        validate_asset_bytes(ASSET_PATH, data)
    except ScenePackError as exc:
        raise HTTPException(status_code=422, detail=f"Invalid self-contained GLB: {exc}") from exc

    owner_id = f"imago:{identity.source_owner_id}"
    source_key = f"imago:{source_scene_id}"
    scene = (
        db.query(Scene)
        .filter(Scene.owner_id == owner_id, Scene.source_scene_id == source_key)
        .one_or_none()
    )
    created = scene is None
    if scene is None:
        scene = Scene(
            id=new_opaque_id("scene_"),
            owner_id=owner_id,
            title=title,
            description=description,
            visibility=visibility,
            status="draft",
            source_scene_id=source_key,
        )
        db.add(scene)
        db.commit()
        db.refresh(scene)
    else:
        scene.title = title
        scene.description = description
        scene.visibility = visibility
        scene.status = "draft"
        db.commit()
        db.refresh(scene)

    manifest = _scene_pack_manifest(
        scene.id, title, source_scene_id, source_revision, source_manifest
    )
    try:
        referenced_paths = validate_v2_scene_manifest(manifest)
    except ScenePackError as exc:
        raise HTTPException(status_code=422, detail=f"Invalid InRealm Scene Pack v2 manifest: {exc}") from exc
    if referenced_paths != {ASSET_PATH}:
        raise HTTPException(status_code=422, detail="Unexpected Scene Pack asset references")

    digest = storage.sha256_bytes(data)
    intent_id = new_opaque_id("upload_")
    intent = build_upload_intent(
        intent_id=intent_id,
        sha256=digest,
        owner_id=owner_id,
        scene_id=scene.id,
        asset_path=ASSET_PATH,
        size_bytes=len(data),
        media_type="model/gltf-binary",
    )

    with digest_lock(digest):
        db.add(intent)
        db.commit()
        try:
            register_asset(
                db,
                owner_id=owner_id,
                scene_id=scene.id,
                asset_path=ASSET_PATH,
                sha256=digest,
                size_bytes=len(data),
                media_type="model/gltf-binary",
            )
            if storage.put_bytes(data) != digest:
                raise RuntimeError("Object storage digest mismatch")
            if not transition_upload_intent(
                db, intent_id=intent_id, expected_state="pending", next_state="stored"
            ):
                raise RuntimeError("Upload intent state conflict")
            db.commit()

            previous_revision = scene.current_revision
            next_revision = previous_revision + 1
            now = datetime.now(timezone.utc)
            claimed = db.execute(
                update(Scene)
                .where(Scene.id == scene.id, Scene.owner_id == owner_id, Scene.current_revision == previous_revision)
                .values(current_revision=next_revision, updated_at=now)
                .execution_options(synchronize_session=False)
            )
            if claimed.rowcount != 1:
                raise HTTPException(status_code=409, detail="Scene changed during Imago export; retry the save")

            revision = SceneRevision(
                scene_id=scene.id,
                revision_number=next_revision,
                manifest_json=json.dumps(manifest, ensure_ascii=False),
            )
            db.add(revision)
            db.flush()
            db.add(
                RevisionAsset(
                    revision_id=revision.id,
                    asset_path=ASSET_PATH,
                    sha256=digest,
                    size_bytes=len(data),
                    media_type="model/gltf-binary",
                )
            )
            db.commit()
            if not transition_upload_intent(
                db, intent_id=intent_id, expected_state="stored", next_state="committed"
            ):
                raise RuntimeError("Upload intent finalization conflict")
            db.commit()
            db.refresh(scene)
            db.refresh(revision)
        except HTTPException:
            db.rollback()
            try:
                if transition_upload_intent(
                    db, intent_id=intent_id, expected_state="pending", next_state="failed"
                ):
                    db.commit()
            except Exception:
                db.rollback()
            raise
        except Exception:
            db.rollback()
            try:
                if transition_upload_intent(
                    db, intent_id=intent_id, expected_state="pending", next_state="failed"
                ):
                    db.commit()
            except Exception:
                db.rollback()
            raise HTTPException(status_code=503, detail="InRealm could not safely persist the Imago scene") from None

    return {
        "sceneId": scene.id,
        "ownerId": scene.owner_id,
        "sourceSceneId": source_scene_id,
        "revisionNumber": revision.revision_number,
        "status": scene.status,
        "visibility": scene.visibility,
        "created": created,
        "assetPath": ASSET_PATH,
        "sha256": digest,
        "message": "Scene saved to InRealm as a draft.",
    }
