"""Content-addressed asset storage with local and private S3-compatible backends."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
from pathlib import Path

from .config import (
    MAX_ASSET_BYTES,
    S3_BUCKET,
    S3_ENDPOINT_URL,
    S3_PREFIX,
    S3_REGION,
    STORAGE_BACKEND,
    STORAGE_DIR,
)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_s3_client = None


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _validate_digest(sha256: str) -> None:
    if not _SHA256_RE.fullmatch(sha256):
        raise ValueError("Invalid SHA-256 digest")


def storage_path(sha256: str) -> Path:
    _validate_digest(sha256)
    # Two-level sharding: ab/cd/<fullhash>
    return STORAGE_DIR / sha256[:2] / sha256[2:4] / sha256


def storage_key(sha256: str) -> str:
    _validate_digest(sha256)
    suffix = f"{sha256[:2]}/{sha256[2:4]}/{sha256}"
    return f"{S3_PREFIX}/{suffix}" if S3_PREFIX else suffix


def _get_s3_client():
    global _s3_client
    if _s3_client is None:
        import boto3

        _s3_client = boto3.client(
            "s3",
            region_name=S3_REGION,
            endpoint_url=S3_ENDPOINT_URL,
        )
    return _s3_client


def _put_local_bytes(path: Path, data: bytes) -> None:
    """Publish a complete local blob atomically at its content-addressed path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # Concurrent writers for the same digest write identical bytes. A same-
    # directory os.replace makes readers see either the old complete blob or
    # the new complete blob, never a partially-written destination.
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, path)
    except BaseException:
        try:
            temporary_path.unlink(missing_ok=True)
        finally:
            raise


def put_bytes(data: bytes) -> str:
    if len(data) > MAX_ASSET_BYTES:
        raise ValueError(f"Asset exceeds {MAX_ASSET_BYTES} byte limit")
    digest = sha256_bytes(data)

    if STORAGE_BACKEND == "s3":
        _get_s3_client().put_object(
            Bucket=S3_BUCKET,
            Key=storage_key(digest),
            Body=data,
            Metadata={"sha256": digest},
        )
        return digest

    path = storage_path(digest)
    # Re-publish atomically even when the destination exists: an interrupted
    # historical write or disk corruption must not make a valid re-upload a no-op.
    _put_local_bytes(path, data)
    return digest


def get_bytes(sha256: str) -> bytes | None:
    _validate_digest(sha256)
    if STORAGE_BACKEND == "s3":
        from botocore.exceptions import ClientError

        try:
            response = _get_s3_client().get_object(Bucket=S3_BUCKET, Key=storage_key(sha256))
            body = response["Body"]
            try:
                data = body.read(MAX_ASSET_BYTES + 1)
            finally:
                body.close()
            if len(data) > MAX_ASSET_BYTES:
                raise ValueError("Stored asset exceeds configured size limit")
            if sha256_bytes(data) != sha256:
                raise ValueError("Stored asset failed SHA-256 integrity check")
            return data
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in {"NoSuchKey", "404", "NotFound"}:
                return None
            raise

    path = storage_path(sha256)
    if not path.is_file():
        return None
    if path.stat().st_size > MAX_ASSET_BYTES:
        raise ValueError("Stored asset exceeds configured size limit")
    data = path.read_bytes()
    if sha256_bytes(data) != sha256:
        raise ValueError("Stored asset failed SHA-256 integrity check")
    return data


def exists(sha256: str) -> bool:
    _validate_digest(sha256)
    if STORAGE_BACKEND == "s3":
        from botocore.exceptions import ClientError

        try:
            _get_s3_client().head_object(Bucket=S3_BUCKET, Key=storage_key(sha256))
            return True
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in {"NoSuchKey", "404", "NotFound"}:
                return False
            raise

    return storage_path(sha256).is_file()


def _safe_scene_relpath(rel_path: str) -> str:
    norm = (rel_path or "").replace("\\", "/").strip("/")
    parts = [p for p in norm.split("/") if p and p not in (".", "..")]
    return "/".join(parts) if parts else "asset.bin"


def scene_storage_dir(scene_id: str) -> Path:
    safe_sid = re.sub(r"[^A-Za-z0-9_.-]", "_", (scene_id or "").strip())
    if not safe_sid:
        raise ValueError("Invalid scene_id")
    return STORAGE_DIR / "scenes" / safe_sid


def scene_storage_key(scene_id: str, rel_path: str) -> str:
    safe_sid = re.sub(r"[^A-Za-z0-9_.-]", "_", (scene_id or "").strip())
    safe_rel = _safe_scene_relpath(rel_path)
    suffix = f"scenes/{safe_sid}/{safe_rel}"
    return f"{S3_PREFIX}/{suffix}" if S3_PREFIX else suffix


def put_scene_bytes(scene_id: str, rel_path: str, data: bytes) -> str:
    """Store a scene-scoped copy of an asset (e.g. GLB) under scenes/{scene_id}/{rel_path}."""
    if len(data) > MAX_ASSET_BYTES:
        raise ValueError(f"Asset exceeds {MAX_ASSET_BYTES} byte limit")
    digest = sha256_bytes(data)
    if STORAGE_BACKEND == "s3":
        _get_s3_client().put_object(
            Bucket=S3_BUCKET,
            Key=scene_storage_key(scene_id, rel_path),
            Body=data,
            Metadata={"sha256": digest, "scene_id": scene_id},
        )
        return digest

    dest = scene_storage_dir(scene_id) / _safe_scene_relpath(rel_path)
    _put_local_bytes(dest, data)
    return digest


def delete_scene_storage(scene_id: str) -> int:
    """Delete all scene-scoped files stored under scenes/{scene_id}/."""
    safe_sid = re.sub(r"[^A-Za-z0-9_.-]", "_", (scene_id or "").strip())
    if not safe_sid:
        return 0
    if STORAGE_BACKEND == "s3":
        client = _get_s3_client()
        prefix = f"{S3_PREFIX}/scenes/{safe_sid}/" if S3_PREFIX else f"scenes/{safe_sid}/"
        deleted = 0
        paginator = client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=prefix):
            objs = [{"Key": obj["Key"]} for obj in page.get("Contents", [])]
            if objs:
                client.delete_objects(Bucket=S3_BUCKET, Delete={"Objects": objs})
                deleted += len(objs)
        return deleted

    root = scene_storage_dir(safe_sid)
    if not root.exists():
        return 0
    count = sum(1 for p in root.rglob("*") if p.is_file())
    shutil.rmtree(root, ignore_errors=True)
    return count


def delete_blob(sha256: str) -> bool:
    """Delete an unreferenced content-addressed blob from local storage or S3."""
    _validate_digest(sha256)
    if STORAGE_BACKEND == "s3":
        from botocore.exceptions import ClientError

        try:
            _get_s3_client().delete_object(Bucket=S3_BUCKET, Key=storage_key(sha256))
            return True
        except ClientError:
            return False

    path = storage_path(sha256)
    if not path.is_file():
        return False
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError:
        return False
