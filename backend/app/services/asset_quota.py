"""Transactional per-owner logical asset quota accounting."""
from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from ..config import OWNER_STORAGE_QUOTA_BYTES
from ..models import Asset, OwnerAssetBlob, OwnerStorageUsage


def register_asset(
    db: Session,
    *,
    owner_id: str,
    scene_id: str,
    asset_path: str,
    sha256: str,
    size_bytes: int,
    media_type: str,
) -> bool:
    """Register an uploaded asset inside the caller's transaction.

    A digest is charged once per owner, regardless of how many scenes or
    logical paths reference it. PostgreSQL row locking serializes quota
    decisions for one owner. The caller must commit or roll back the session.
    Returns True only when a new Asset row was inserted.
    """
    dialect = db.bind.dialect.name if db.bind is not None else ""
    values = {
        "owner_id": owner_id,
        "used_bytes": 0,
        "quota_bytes": OWNER_STORAGE_QUOTA_BYTES,
    }
    if dialect == "postgresql":
        stmt = pg_insert(OwnerStorageUsage).values(**values).on_conflict_do_nothing(
            index_elements=["owner_id"]
        )
    elif dialect == "sqlite":
        stmt = sqlite_insert(OwnerStorageUsage).values(**values).on_conflict_do_nothing(
            index_elements=["owner_id"]
        )
    else:
        raise RuntimeError(f"Unsupported database dialect for quota accounting: {dialect}")
    db.execute(stmt)

    usage = db.execute(
        select(OwnerStorageUsage)
        .where(OwnerStorageUsage.owner_id == owner_id)
        .with_for_update()
    ).scalar_one()

    existing_asset = db.execute(
        select(Asset).where(
            Asset.scene_id == scene_id,
            Asset.asset_path == asset_path,
            Asset.sha256 == sha256,
        )
    ).scalar_one_or_none()
    if existing_asset is not None:
        return False

    owner_blob = db.get(OwnerAssetBlob, (owner_id, sha256))
    if owner_blob is None:
        if usage.used_bytes + size_bytes > usage.quota_bytes:
            raise HTTPException(
                status_code=413,
                detail="Owner storage quota exceeded",
            )
        db.add(
            OwnerAssetBlob(
                owner_id=owner_id,
                sha256=sha256,
                size_bytes=size_bytes,
            )
        )
        usage.used_bytes += size_bytes
    elif owner_blob.size_bytes != size_bytes:
        raise ValueError("Asset digest is already registered with a different size")

    db.add(
        Asset(
            scene_id=scene_id,
            asset_path=asset_path,
            sha256=sha256,
            size_bytes=size_bytes,
            media_type=media_type,
        )
    )
    db.flush()
    return True
