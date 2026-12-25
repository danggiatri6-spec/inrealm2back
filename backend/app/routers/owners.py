"""Privileged owner credential provisioning and revocation."""
from __future__ import annotations

import hmac
from datetime import datetime, timezone
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..config import PROVISIONING_KEY
from ..database import get_db
from ..models import OwnerCredential, RegionOwnerGrant
from ..schemas import OwnerCredentialCreate, OwnerCredentialOut, OwnerCredentialRevokeOut
from ..security import hash_token, new_opaque_id

router = APIRouter(prefix="/api/v1/admin/owners", tags=["owner provisioning"])


def require_provisioning_key(
    x_provisioning_key: Annotated[str | None, Header(alias="X-InRealm-Provisioning-Key")] = None,
) -> None:
    if not PROVISIONING_KEY:
        raise HTTPException(status_code=503, detail="Owner provisioning is not configured")
    if not x_provisioning_key or not hmac.compare_digest(x_provisioning_key, PROVISIONING_KEY):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid provisioning credential")


@router.post("", response_model=OwnerCredentialOut, status_code=201)
def create_owner_credential(
    body: OwnerCredentialCreate,
    _: None = Depends(require_provisioning_key),
    db: Session = Depends(get_db),
) -> OwnerCredentialOut:
    raw_key = new_opaque_id("irk_", 32)
    row = OwnerCredential(
        id=new_opaque_id("oc_"),
        owner_id=body.owner_id,
        token_hash=hash_token(raw_key),
        label=body.label,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return OwnerCredentialOut(
        credential_id=row.id,
        owner_id=row.owner_id,
        api_key=raw_key,
        created_at=row.created_at,
    )


@router.post("/{credential_id}/revoke", response_model=OwnerCredentialRevokeOut)
def revoke_owner_credential(
    credential_id: str,
    _: None = Depends(require_provisioning_key),
    db: Session = Depends(get_db),
) -> OwnerCredentialRevokeOut:
    row = db.query(OwnerCredential).filter(OwnerCredential.id == credential_id).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Owner credential not found")
    if not row.revoked:
        row.revoked = True
        row.revoked_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(row)
    return OwnerCredentialRevokeOut(
        credential_id=row.id,
        revoked=row.revoked,
        revoked_at=row.revoked_at or datetime.now(timezone.utc),
    )


class RegionOwnerGrantIn(BaseModel):
    avatar_uuid: str
    region_name: str = Field(min_length=1, max_length=128)
    region_corner: str = Field(default="", max_length=128)


@router.post("/region-owner-grants", status_code=201)
def create_region_owner_grant(
    body: RegionOwnerGrantIn,
    _: None = Depends(require_provisioning_key),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    try:
        avatar_uuid = str(uuid.UUID(body.avatar_uuid.strip())).lower()
    except (ValueError, AttributeError):
        raise HTTPException(status_code=422, detail="Avatar UUID must be a valid UUID")
    region_name = body.region_name.strip()
    region_corner = body.region_corner.strip()
    if not region_name:
        raise HTTPException(status_code=422, detail="Region name is required")
    existing = db.query(RegionOwnerGrant).filter(
        RegionOwnerGrant.avatar_uuid == avatar_uuid,
        RegionOwnerGrant.region_name == region_name,
        RegionOwnerGrant.region_corner == region_corner,
    ).one_or_none()
    if existing is not None:
        existing.enabled = True
        existing.revoked_at = None
        db.commit()
        return {"grantId": existing.id, "avatarUuid": avatar_uuid, "regionName": region_name, "regionCorner": region_corner, "enabled": True}
    grant = RegionOwnerGrant(
        id=new_opaque_id("rog_"),
        avatar_uuid=avatar_uuid,
        region_name=region_name,
        region_corner=region_corner,
        granted_by_owner_id="platform-provisioning",
        enabled=True,
    )
    db.add(grant)
    db.commit()
    return {"grantId": grant.id, "avatarUuid": avatar_uuid, "regionName": region_name, "regionCorner": region_corner, "enabled": True}


@router.delete("/region-owner-grants/{grant_id}")
def revoke_region_owner_grant(
    grant_id: str,
    _: None = Depends(require_provisioning_key),
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    grant = db.query(RegionOwnerGrant).filter(RegionOwnerGrant.id == grant_id).one_or_none()
    if grant is None:
        raise HTTPException(status_code=404, detail="Region Owner grant not found")
    grant.enabled = False
    grant.revoked_at = datetime.now(timezone.utc)
    db.commit()
    return {"revoked": True}
