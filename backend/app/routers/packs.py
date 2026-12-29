"""Scene Pack v1 export and import endpoints."""
from __future__ import annotations

import io
import json
import mimetypes
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from sqlalchemy.orm import Session

from .. import storage
from ..database import get_db
from ..models import Asset, RevisionAsset, Scene, SceneRevision
from ..schemas import RevisionOut, SceneOut, ScenePackImportOut
from ..security import new_opaque_id, require_owner
from ..services.asset_quota import register_asset
from ..services.digest_lock import digest_locks
from ..services.upload_intents import build_upload_intent, transition_upload_intent

router = APIRouter(prefix="/api/v1", tags=["scene-packs"])

MAX_IMPORT_ARCHIVE_BYTES = 256 * 1024 * 1024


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


@router.get("/scenes/{scene_id}/pack")
def export_scene_pack(
    scene_id: str,
    owner_id: Annotated[str, Depends(require_owner)],
    revision_number: int | None = None,
    db: Session = Depends(get_db),
) -> Response:
    """Export an owned Scene revision as a self-contained .inrealm ZIP archive."""
    scene = db.query(Scene).filter(Scene.id == scene_id, Scene.owner_id == owner_id).one_or_none()
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")

    target_rev = revision_number if revision_number is not None else scene.current_revision
    if target_rev < 1:
        raise HTTPException(status_code=422, detail="Scene has no published revision to export")

    rev = (
        db.query(SceneRevision)
        .filter(SceneRevision.scene_id == scene_id, SceneRevision.revision_number == target_rev)
        .one_or_none()
    )
    if rev is None:
        raise HTTPException(status_code=404, detail="Revision not found")

    try:
        from packages.scene_pack.inrealm_scene_pack import (
            MANIFEST_NAME,
            ScenePackError,
            validate_asset_bytes,
            validate_manifest,
        )
    except ImportError as exc:
        raise HTTPException(status_code=503, detail="Scene Pack library is unavailable") from exc

    manifest = json.loads(rev.manifest_json)
    try:
        refs = validate_manifest(manifest)
    except ScenePackError as exc:
        raise HTTPException(status_code=422, detail=f"Invalid revision manifest: {exc}") from exc

    links = {
        row.asset_path: row
        for row in db.query(RevisionAsset).filter(RevisionAsset.revision_id == rev.id).all()
    }
    if set(refs) != set(links):
        raise HTTPException(status_code=422, detail="Revision asset links do not match manifest")

    payloads: dict[str, bytes] = {}
    for path in sorted(refs):
        link = links[path]
        data = storage.get_bytes(link.sha256)
        if data is None:
            raise HTTPException(status_code=422, detail=f"Referenced asset is missing from storage: {path}")
        try:
            validate_asset_bytes(path, data)
        except ScenePackError as exc:
            raise HTTPException(status_code=422, detail=f"Asset validation failed for {path}: {exc}") from exc
        payloads[path] = data

    buf = io.BytesIO()
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        archive.writestr(MANIFEST_NAME, manifest_bytes)
        for path, data in payloads.items():
            archive.writestr(path, data)

    filename = f"{scene_id}-rev{target_rev}.inrealm"
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/packs/import", response_model=ScenePackImportOut, status_code=201)
async def import_scene_pack(
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
    file: UploadFile = File(...),
) -> ScenePackImportOut:
    """Validate and import a .inrealm ZIP archive as a new draft Scene (never overwrites existing Scenes)."""
    try:
        from packages.scene_pack.inrealm_scene_pack import ScenePackError, import_pack
    except ImportError as exc:
        raise HTTPException(status_code=503, detail="Scene Pack library is unavailable") from exc

    archive_bytes = await file.read(MAX_IMPORT_ARCHIVE_BYTES + 1)
    if len(archive_bytes) > MAX_IMPORT_ARCHIVE_BYTES:
        raise HTTPException(status_code=413, detail="Scene Pack archive exceeds maximum allowed size")

    with tempfile.TemporaryDirectory(prefix="inrealm-import-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        pack_file = tmp_root / "upload.inrealm"
        extract_dir = tmp_root / "extracted"
        pack_file.write_bytes(archive_bytes)

        try:
            source_manifest = import_pack(pack_file, extract_dir)
        except ScenePackError as exc:
            raise HTTPException(status_code=422, detail=f"Invalid Scene Pack: {exc}") from exc

        # Collect extracted asset files and compute digests before acquiring locks
        files_to_store: list[tuple[str, bytes, str, str]] = []
        for path_obj in sorted(extract_dir.rglob("*")):
            if not path_obj.is_file() or path_obj.name == "manifest.json":
                continue
            rel_path = path_obj.relative_to(extract_dir).as_posix()
            data = path_obj.read_bytes()
            digest = storage.sha256_bytes(data)
            guessed_type, _ = mimetypes.guess_type(rel_path)
            if rel_path.endswith(".glb"):
                media_type = "model/gltf-binary"
            elif rel_path.endswith(".gltf"):
                media_type = "model/gltf+json"
            else:
                media_type = guessed_type or "application/octet-stream"
            files_to_store.append((rel_path, data, digest, media_type))

        new_scene_id = new_opaque_id("scene_")
        now = datetime.now(timezone.utc)
        now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")

        imported_manifest = json.loads(json.dumps(source_manifest))
        source_scene = imported_manifest.get("scene") or {}
        if isinstance(source_scene.get("id"), str) and source_scene["id"]:
            imported_manifest["scene"]["sourceSceneId"] = source_scene["id"]
        imported_manifest["scene"]["id"] = new_scene_id
        imported_manifest["scene"]["createdAt"] = now_iso
        imported_manifest["scene"]["updatedAt"] = now_iso

        unique_digests = {item[2] for item in files_to_store}
        with digest_locks(unique_digests):
            intents: list[tuple[str, str]] = []
            for rel_path, data, digest, media_type in files_to_store:
                intent_id = new_opaque_id("upload_")
                intent = build_upload_intent(
                    intent_id=intent_id,
                    sha256=digest,
                    owner_id=owner_id,
                    scene_id=new_scene_id,
                    asset_path=rel_path,
                    size_bytes=len(data),
                    media_type=media_type,
                    now=now,
                )
                db.add(intent)
                intents.append((intent_id, digest))
            db.commit()

            try:
                scene = Scene(
                    id=new_scene_id,
                    owner_id=owner_id,
                    title=str(imported_manifest["scene"]["title"]).strip(),
                    description=str(imported_manifest["scene"].get("description") or ""),
                    visibility="private",
                    status="draft",
                    current_revision=1,
                    source_scene_id=imported_manifest["scene"].get("sourceSceneId"),
                )
                db.add(scene)
                db.flush()

                for rel_path, data, digest, media_type in files_to_store:
                    register_asset(
                        db,
                        owner_id=owner_id,
                        scene_id=new_scene_id,
                        asset_path=rel_path,
                        sha256=digest,
                        size_bytes=len(data),
                        media_type=media_type,
                    )
                    stored_digest = storage.put_bytes(data)
                    if stored_digest != digest:
                        raise RuntimeError("Storage digest mismatch during pack import")
                    storage.put_scene_bytes(new_scene_id, rel_path, data)

                rev = SceneRevision(
                    scene_id=new_scene_id,
                    revision_number=1,
                    manifest_json=json.dumps(imported_manifest, ensure_ascii=False),
                )
                db.add(rev)
                db.flush()

                for rel_path, data, digest, media_type in files_to_store:
                    db.add(
                        RevisionAsset(
                            revision_id=rev.id,
                            asset_path=rel_path,
                            sha256=digest,
                            size_bytes=len(data),
                            media_type=media_type,
                        )
                    )

                for intent_id, _ in intents:
                    transition_upload_intent(
                        db, intent_id=intent_id, expected_state="pending", next_state="stored", now=now
                    )
                db.commit()

                for intent_id, _ in intents:
                    transition_upload_intent(
                        db, intent_id=intent_id, expected_state="stored", next_state="committed", now=now
                    )
                db.commit()
                db.refresh(scene)
                db.refresh(rev)
            except Exception:
                db.rollback()
                for intent_id, _ in intents:
                    try:
                        if transition_upload_intent(
                            db, intent_id=intent_id, expected_state="pending", next_state="failed"
                        ):
                            db.commit()
                    except Exception:
                        db.rollback()
                raise

        return ScenePackImportOut(
            scene=_scene_out(scene),
            revision=RevisionOut(
                scene_id=new_scene_id,
                revision_number=1,
                manifest=imported_manifest,
                created_at=rev.created_at,
            ),
            imported_assets=len(files_to_store),
        )


def _safe_zip_relpath(name: str) -> str | None:
    norm = name.replace("\\", "/").strip("/")
    if not norm or norm.endswith("/") or "\x00" in norm:
        return None
    parts = [p for p in norm.split("/") if p]
    if any(p in (".", "..") for p in parts):
        return None
    return "/".join(parts)


def _collect_bundle_asset_refs(manifest: dict) -> list[str]:
    refs: list[str] = []
    seen: set[str] = set()

    def _add(val: object) -> None:
        if isinstance(val, str):
            p = _safe_zip_relpath(val)
            if p and p not in seen:
                seen.add(p)
                refs.append(p)

    terrain = manifest.get("terrain")
    if isinstance(terrain, dict):
        _add(terrain.get("heightmap"))
        _add(terrain.get("splatmap"))
        _add(terrain.get("normalmap"))
        _add(terrain.get("albedo"))
        _add(terrain.get("flowmap"))
    water = manifest.get("water")
    if isinstance(water, str):
        _add(water)
    elif isinstance(water, dict):
        _add(water.get("asset"))
        _add(water.get("config"))
        _add(water.get("flowmap"))

    content = manifest.get("content")
    if isinstance(content, dict):
        models = content.get("models")
        if isinstance(models, list):
            for item in models:
                if isinstance(item, dict):
                    _add(item.get("asset"))
        for list_key in ("assets", "textures", "audio"):
            arr = content.get(list_key)
            if isinstance(arr, list):
                for item in arr:
                    if isinstance(item, str):
                        _add(item)
                    elif isinstance(item, dict):
                        _add(item.get("asset") or item.get("path"))

    return refs


@router.post("/packs/import-bundle", response_model=ScenePackImportOut, status_code=201)
async def import_viewer_scene_bundle(
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
    file: UploadFile = File(...),
    title: str | None = Form(default=None),
    visibility: str = Form(default="public"),
    publish: bool = Form(default=True),
    capabilities_json: str | None = Form(default=None),
) -> ScenePackImportOut:
    """Import a Viewer Scene Bundle ZIP (formatVersion 1 manifest.json + terrain/water/models/*) and create a Scene."""
    if visibility not in ("public", "unlisted", "private"):
        raise HTTPException(status_code=422, detail="Invalid visibility (must be public, unlisted, or private)")

    archive_bytes = await file.read(MAX_IMPORT_ARCHIVE_BYTES + 1)
    if len(archive_bytes) > MAX_IMPORT_ARCHIVE_BYTES:
        raise HTTPException(status_code=413, detail="Scene bundle archive exceeds maximum allowed size")

    try:
        zf = zipfile.ZipFile(io.BytesIO(archive_bytes), "r")
    except zipfile.BadZipFile as exc:
        raise HTTPException(status_code=422, detail="Uploaded file is not a valid ZIP archive") from exc

    with zf:
        entries: dict[str, bytes] = {}
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = _safe_zip_relpath(info.filename)
            if not rel:
                continue
            entries[rel] = zf.read(info)

    # Support either root-level manifest.json or a single top-level directory containing manifest.json
    manifest_key = None
    prefix = ""
    if "manifest.json" in entries:
        manifest_key = "manifest.json"
    else:
        candidates = [k for k in entries if k.endswith("/manifest.json") and k.count("/") == 1]
        if len(candidates) == 1:
            manifest_key = candidates[0]
            prefix = manifest_key.rsplit("/", 1)[0] + "/"

    if not manifest_key:
        raise HTTPException(status_code=422, detail="ZIP archive must contain manifest.json")

    try:
        manifest = json.loads(entries[manifest_key].decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Invalid manifest.json: {exc}") from exc

    if not isinstance(manifest, dict):
        raise HTTPException(status_code=422, detail="manifest.json must be a JSON object")

    asset_refs = _collect_bundle_asset_refs(manifest)
    if not asset_refs:
        # Fallback for generic .inrealm / .inrealmscene ZIP packs: collect all asset files in archive
        skip_names = {"manifest.json", "assets.json", "readme_import.txt", "readme.txt", "readme.md"}
        for full_rel in sorted(entries.keys()):
            if prefix and not full_rel.startswith(prefix):
                continue
            rel = full_rel[len(prefix):] if prefix else full_rel
            if not rel or rel.lower() in skip_names or rel.startswith("__MACOSX/"):
                continue
            asset_refs.append(rel)
    if not asset_refs:
        raise HTTPException(status_code=422, detail="manifest.json does not reference any terrain, water, or model assets")

    files_to_store: list[tuple[str, bytes, str, str]] = []
    missing_assets: list[str] = []
    for rel_path in sorted(asset_refs):
        zip_path = prefix + rel_path
        data = entries.get(zip_path)
        if data is None:
            missing_assets.append(rel_path)
            continue
        digest = storage.sha256_bytes(data)
        guessed_type, _ = mimetypes.guess_type(rel_path)
        if rel_path.endswith(".glb"):
            media_type = "model/gltf-binary"
        elif rel_path.endswith(".gltf"):
            media_type = "model/gltf+json"
        elif rel_path.endswith(".json"):
            media_type = "application/json"
        elif rel_path.endswith(".png"):
            media_type = "image/png"
        else:
            media_type = guessed_type or "application/octet-stream"
        files_to_store.append((rel_path, data, digest, media_type))

    if missing_assets:
        preview_missing = ", ".join(missing_assets[:5])
        raise HTTPException(
            status_code=422,
            detail=f"Bundle ZIP is missing {len(missing_assets)} referenced asset(s): {preview_missing}",
        )

    new_scene_id = new_opaque_id("scene_")
    now = datetime.now(timezone.utc)

    source_scene_id = manifest.get("sceneId")
    if not isinstance(source_scene_id, str) or not source_scene_id.strip():
        source_scene_id = (manifest.get("scene") or {}).get("id") if isinstance(manifest.get("scene"), dict) else None

    resolved_title = (title or "").strip()
    if not resolved_title:
        resolved_title = str(
            manifest.get("name")
            or ((manifest.get("scene") or {}).get("title") if isinstance(manifest.get("scene"), dict) else "")
            or (Path(file.filename or "Imported Bundle").stem)
        ).strip()
    if not resolved_title:
        resolved_title = f"Bundle Scene {new_scene_id[-6:]}"

    imported_manifest = json.loads(json.dumps(manifest))
    imported_manifest["sceneId"] = new_scene_id
    imported_manifest["name"] = resolved_title

    if capabilities_json:
        try:
            caps = json.loads(capabilities_json)
            if isinstance(caps, dict):
                imported_manifest["capabilities"] = {
                    "sky": bool(caps.get("sky", True)),
                    "ocean": bool(caps.get("ocean", False)),
                    "river_lake": bool(caps.get("river_lake", True)),
                    "season": bool(caps.get("season", True)),
                    "wind": bool(caps.get("wind", True)),
                    "foliage_scale": bool(caps.get("foliage_scale", True)),
                }
        except Exception:
            pass
    elif "capabilities" not in imported_manifest:
        imported_manifest["capabilities"] = {
            "sky": True,
            "ocean": False,
            "river_lake": bool(imported_manifest.get("water")),
            "season": True,
            "wind": True,
            "foliage_scale": True,
        }

    model_count = 0
    if isinstance(imported_manifest.get("content"), dict) and isinstance(imported_manifest["content"].get("models"), list):
        model_count = len(imported_manifest["content"]["models"])
    description = f"Imported from bundle ZIP ({len(files_to_store)} unique assets, {model_count} placed instances)."

    unique_digests = {item[2] for item in files_to_store}
    with digest_locks(unique_digests):
        intents: list[tuple[str, str]] = []
        for rel_path, data, digest, media_type in files_to_store:
            intent_id = new_opaque_id("upload_")
            intent = build_upload_intent(
                intent_id=intent_id,
                sha256=digest,
                owner_id=owner_id,
                scene_id=new_scene_id,
                asset_path=rel_path,
                size_bytes=len(data),
                media_type=media_type,
                now=now,
            )
            db.add(intent)
            intents.append((intent_id, digest))
        db.commit()

        try:
            scene = Scene(
                id=new_scene_id,
                owner_id=owner_id,
                title=resolved_title,
                description=description,
                visibility=visibility,
                status="published" if publish else "draft",
                current_revision=1,
                source_scene_id=str(source_scene_id) if source_scene_id else None,
            )
            db.add(scene)
            db.flush()

            for rel_path, data, digest, media_type in files_to_store:
                register_asset(
                    db,
                    owner_id=owner_id,
                    scene_id=new_scene_id,
                    asset_path=rel_path,
                    sha256=digest,
                    size_bytes=len(data),
                    media_type=media_type,
                )
                stored_digest = storage.put_bytes(data)
                if stored_digest != digest:
                    raise RuntimeError("Storage digest mismatch during bundle import")
                storage.put_scene_bytes(new_scene_id, rel_path, data)

            rev = SceneRevision(
                scene_id=new_scene_id,
                revision_number=1,
                manifest_json=json.dumps(imported_manifest, ensure_ascii=False),
            )
            db.add(rev)
            db.flush()

            for rel_path, data, digest, media_type in files_to_store:
                db.add(
                    RevisionAsset(
                        revision_id=rev.id,
                        asset_path=rel_path,
                        sha256=digest,
                        size_bytes=len(data),
                        media_type=media_type,
                    )
                )

            for intent_id, _ in intents:
                transition_upload_intent(
                    db, intent_id=intent_id, expected_state="pending", next_state="stored", now=now
                )
            db.commit()

            for intent_id, _ in intents:
                transition_upload_intent(
                    db, intent_id=intent_id, expected_state="stored", next_state="committed", now=now
                )
            db.commit()
            db.refresh(scene)
            db.refresh(rev)
        except Exception:
            db.rollback()
            for intent_id, _ in intents:
                try:
                    if transition_upload_intent(
                        db, intent_id=intent_id, expected_state="pending", next_state="failed"
                    ):
                        db.commit()
                except Exception:
                    db.rollback()
            raise

    return ScenePackImportOut(
        scene=_scene_out(scene),
        revision=RevisionOut(
            scene_id=new_scene_id,
            revision_number=1,
            manifest=imported_manifest,
            created_at=rev.created_at,
        ),
        imported_assets=len(files_to_store),
    )
