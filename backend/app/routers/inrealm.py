"""SL-linked InRealm inventory and parcel instance API.

SL avatar identity is resolved exclusively from a server-issued viewer session
token (``Authorization: Bearer`` / ``X-InRealm-Viewer-Session``) that is bound to
one attested avatar; client-supplied avatar UUID / username headers are ignored.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import uuid
from urllib.parse import urlsplit
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field, HttpUrl
from sqlalchemy.orm import Session

from ..config import APP_ENV, ASSET_ALLOWED_HOSTS, INREALM_CHECKOUT_SECRET
from ..database import get_db
from ..models import InRealmParcelAccess, InRealmParcelInstance, InRealmSLInventoryItem
from ..security import SLIdentity, require_owner, require_sl_avatar, new_opaque_id

router = APIRouter(prefix="/api/v1/inrealm", tags=["inrealm-sl"])


class ParcelAccessUpdate(BaseModel):
    parcel_owner_avatar_uuid: str = Field(min_length=36, max_length=36)
    builder_avatar_uuids: list[str] = Field(default_factory=list, max_length=256)
    enabled: bool = True


def _normalize_avatar_uuid(value: str) -> str:
    try:
        return str(uuid.UUID(value.strip())).lower()
    except (ValueError, AttributeError):
        raise HTTPException(status_code=422, detail="Avatar UUID must be a valid UUID")


def _identity_can_build_on_parcel(access: InRealmParcelAccess | None, avatar_uuid: str) -> bool:
    if access is None or not access.enabled:
        return False
    try:
        builders = set(json.loads(access.builder_avatar_uuids_json or "[]"))
    except ValueError:
        return False
    if not isinstance(builders, set):
        return False
    return avatar_uuid == access.parcel_owner_avatar_uuid or avatar_uuid in builders


def _require_parcel_build_access(db: Session, parcel_uuid: str, identity: SLIdentity) -> InRealmParcelAccess:
    access = db.query(InRealmParcelAccess).filter(
        InRealmParcelAccess.parcel_uuid == parcel_uuid,
        InRealmParcelAccess.enabled.is_(True),
    ).one_or_none()
    if not _identity_can_build_on_parcel(access, identity.avatar_uuid):
        raise HTTPException(status_code=403, detail="Avatar does not have build permission on this parcel")
    return access


@router.put("/owner/parcels/{parcel_uuid}/access")
def set_parcel_access(
    parcel_uuid: str,
    body: ParcelAccessUpdate,
    manager_owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Provision parcel owner/builders from the trusted owner console."""
    parcel = _parcel_uuid(parcel_uuid)
    parcel_owner = _normalize_avatar_uuid(body.parcel_owner_avatar_uuid)
    builders = sorted({_normalize_avatar_uuid(value) for value in body.builder_avatar_uuids})
    access = db.query(InRealmParcelAccess).filter(
        InRealmParcelAccess.parcel_uuid == parcel,
        InRealmParcelAccess.manager_owner_id == manager_owner_id,
    ).one_or_none()
    other_manager = db.query(InRealmParcelAccess).filter(
        InRealmParcelAccess.parcel_uuid == parcel,
        InRealmParcelAccess.manager_owner_id != manager_owner_id,
    ).one_or_none()
    if other_manager is not None:
        raise HTTPException(status_code=409, detail="Parcel is managed by another owner account")
    if access is None:
        access = InRealmParcelAccess(
            parcel_uuid=parcel,
            manager_owner_id=manager_owner_id,
            parcel_owner_avatar_uuid=parcel_owner,
            builder_avatar_uuids_json=json.dumps(builders),
            enabled=body.enabled,
        )
        db.add(access)
    else:
        access.parcel_owner_avatar_uuid = parcel_owner
        access.builder_avatar_uuids_json = json.dumps(builders)
        access.enabled = body.enabled
        access.updated_at = datetime.now(timezone.utc)
    db.commit()
    return {
        "parcelUuid": parcel,
        "parcelOwnerAvatarUuid": parcel_owner,
        "builderAvatarUuids": builders,
        "enabled": access.enabled,
    }


@router.get("/owner/parcels/{parcel_uuid}/access")
def get_parcel_access(
    parcel_uuid: str,
    manager_owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    parcel = _parcel_uuid(parcel_uuid)
    access = db.query(InRealmParcelAccess).filter(
        InRealmParcelAccess.parcel_uuid == parcel,
        InRealmParcelAccess.manager_owner_id == manager_owner_id,
    ).one_or_none()
    if access is None:
        raise HTTPException(status_code=404, detail="Parcel access configuration not found")
    return {
        "parcelUuid": parcel,
        "parcelOwnerAvatarUuid": access.parcel_owner_avatar_uuid,
        "builderAvatarUuids": json.loads(access.builder_avatar_uuids_json or "[]"),
        "enabled": access.enabled,
    }


@router.delete("/owner/parcels/{parcel_uuid}/access")
def delete_parcel_access(
    parcel_uuid: str,
    manager_owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    parcel = _parcel_uuid(parcel_uuid)
    access = db.query(InRealmParcelAccess).filter(
        InRealmParcelAccess.parcel_uuid == parcel,
        InRealmParcelAccess.manager_owner_id == manager_owner_id,
    ).one_or_none()
    if access is None:
        raise HTTPException(status_code=404, detail="Parcel access configuration not found")
    db.delete(access)
    db.commit()
    return {"deleted": True}


class GuestPurchaseIn(BaseModel):
    checkout_signature: str = Field(default="", max_length=64)
    purchase_ref: str = Field(min_length=8, max_length=128)
    asset_id: str = Field(min_length=1, max_length=128)
    asset_url: HttpUrl
    name: str = Field(min_length=1, max_length=160)
    category: str = Field(default="decor", max_length=64)
    allow_copy: bool = True


class GuestOrderIn(BaseModel):
    checkout_signature: str = Field(min_length=64, max_length=64)
    purchase_ref: str = Field(min_length=8, max_length=128)
    sl_username: str = Field(min_length=1, max_length=64)
    asset_id: str = Field(min_length=1, max_length=128)
    asset_url: HttpUrl
    name: str = Field(min_length=1, max_length=160)
    category: str = Field(default="decor", max_length=64)
    allow_copy: bool = True


class ParcelInstanceCreate(BaseModel):
    inventory_item_id: str = Field(min_length=1, max_length=64)
    position: list[float] = Field(default_factory=lambda: [0.0, 0.0, 0.0], min_length=3, max_length=3)
    rotation: list[float] = Field(default_factory=lambda: [0.0, 0.0, 0.0], min_length=3, max_length=3)
    scale: list[float] = Field(default_factory=lambda: [1.0, 1.0, 1.0], min_length=3, max_length=3)


class ParcelInstanceUpdate(BaseModel):
    position: list[float] | None = Field(default=None, min_length=3, max_length=3)
    rotation: list[float] | None = Field(default=None, min_length=3, max_length=3)
    scale: list[float] | None = Field(default=None, min_length=3, max_length=3)


class CopyInstanceIn(BaseModel):
    offset: list[float] = Field(default_factory=lambda: [0.5, 0.0, 0.0], min_length=3, max_length=3)


def _validate_asset_url(value: str) -> None:
    parsed = urlsplit(value)
    if parsed.username or parsed.password or not parsed.hostname:
        raise HTTPException(status_code=422, detail="Asset URL must not contain credentials and must include a hostname")
    if APP_ENV == "production":
        if parsed.scheme != "https":
            raise HTTPException(status_code=422, detail="Production asset URLs must use HTTPS")
        if parsed.hostname.lower() not in ASSET_ALLOWED_HOSTS:
            raise HTTPException(status_code=422, detail="Asset URL host is not in INREALM_ASSET_ALLOWED_HOSTS")


def _checkout_signature(payload: str) -> str:
    if not INREALM_CHECKOUT_SECRET:
        return ""
    return hmac.new(INREALM_CHECKOUT_SECRET.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()


def _verify_checkout_signature(supplied: str, payload: str) -> None:
    if not INREALM_CHECKOUT_SECRET:
        return
    expected = _checkout_signature(payload)
    if not hmac.compare_digest(expected, supplied.strip().lower()):
        raise HTTPException(status_code=401, detail="Invalid checkout entitlement signature")


def _parcel_uuid(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError):
        raise HTTPException(status_code=422, detail="parcelUuid must be a valid UUID")


def _inventory_out(item: InRealmSLInventoryItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "assetId": item.asset_id,
        "assetUrl": item.asset_url,
        "name": item.name,
        "category": item.category,
        "allowCopy": item.allow_copy,
        "deployedCount": item.deployed_count,
        "createdAt": item.created_at.isoformat(),
    }


def _instance_out(row: InRealmParcelInstance, viewer_avatar_uuid: str | None = None) -> dict[str, Any]:
    return {
        "id": row.id,
        "parcelUuid": row.parcel_uuid,
        "ownedItemId": row.inventory_item_id if viewer_avatar_uuid is None or row.owner_avatar_uuid == viewer_avatar_uuid else "",
        "assetId": row.asset_id,
        "assetUrl": row.asset_url,
        "name": row.name,
        "allowCopy": row.allow_copy and (viewer_avatar_uuid is None or row.owner_avatar_uuid == viewer_avatar_uuid),
        "canModify": viewer_avatar_uuid is None or row.owner_avatar_uuid == viewer_avatar_uuid,
        "position": json.loads(row.position_json),
        "rotation": json.loads(row.rotation_json),
        "scale": json.loads(row.scale_json),
        "createdAt": row.created_at.isoformat(),
        "updatedAt": row.updated_at.isoformat(),
    }


@router.get("/inventory")
def list_inventory(
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    rows = (
        db.query(InRealmSLInventoryItem)
        .filter(InRealmSLInventoryItem.sl_avatar_uuid == identity.avatar_uuid)
        .order_by(InRealmSLInventoryItem.created_at.desc())
        .all()
    )
    return {"items": [_inventory_out(row) for row in rows]}


@router.post("/guest-purchase", status_code=status.HTTP_201_CREATED)
def guest_purchase(
    body: GuestPurchaseIn,
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Deliver a purchased/free catalog item to the authenticated SL identity.

    The checkout service must call this only after validating payment or a free
    item entitlement. purchase_ref makes retries idempotent.
    """
    _validate_asset_url(str(body.asset_url))
    payload = "|".join([
        body.purchase_ref,
        identity.avatar_uuid,
        body.asset_id.strip(),
        str(body.asset_url),
        body.name.strip(),
        body.category.strip().lower() or "decor",
        "1" if body.allow_copy else "0",
    ])
    _verify_checkout_signature(body.checkout_signature, payload)
    existing = (
        db.query(InRealmSLInventoryItem)
        .filter(InRealmSLInventoryItem.purchase_ref == body.purchase_ref)
        .one_or_none()
    )
    if existing:
        if existing.sl_avatar_uuid != identity.avatar_uuid:
            raise HTTPException(status_code=409, detail="Purchase reference already belongs to another avatar")
        return {"item": _inventory_out(existing), "alreadyDelivered": True}

    item = InRealmSLInventoryItem(
        id=new_opaque_id("inv_", 18),
        sl_avatar_uuid=identity.avatar_uuid,
        sl_username=identity.username,
        purchase_ref=body.purchase_ref,
        asset_id=body.asset_id.strip(),
        asset_url=str(body.asset_url),
        name=body.name.strip(),
        category=body.category.strip().lower() or "decor",
        allow_copy=body.allow_copy,
        deployed_count=0,
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    return {"item": _inventory_out(item), "alreadyDelivered": False}




@router.post("/guest-orders", status_code=status.HTTP_201_CREATED)
def create_username_order(
    body: GuestOrderIn,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Record a checkout-signed order awaiting first-login SL username claim."""
    username = body.sl_username.strip().lower()
    _validate_asset_url(str(body.asset_url))
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", username):
        raise HTTPException(status_code=422, detail="Invalid SL username")
    payload = "|".join([
        body.purchase_ref,
        username,
        body.asset_id.strip(),
        str(body.asset_url),
        body.name.strip(),
        body.category.strip().lower() or "decor",
        "1" if body.allow_copy else "0",
    ])
    _verify_checkout_signature(body.checkout_signature, payload)
    existing = (
        db.query(InRealmSLInventoryItem)
        .filter(InRealmSLInventoryItem.purchase_ref == body.purchase_ref)
        .one_or_none()
    )
    if existing:
        if existing.sl_username != username:
            raise HTTPException(status_code=409, detail="Purchase reference already belongs to another username")
        return {"purchaseRef": existing.purchase_ref, "alreadyRecorded": True}
    item = InRealmSLInventoryItem(
        id=new_opaque_id("inv_", 18),
        sl_avatar_uuid=None,
        sl_username=username,
        purchase_ref=body.purchase_ref,
        asset_id=body.asset_id.strip(),
        asset_url=str(body.asset_url),
        name=body.name.strip(),
        category=body.category.strip().lower() or "decor",
        allow_copy=body.allow_copy,
        deployed_count=0,
    )
    db.add(item)
    db.commit()
    return {"purchaseRef": item.purchase_ref, "alreadyRecorded": False}


@router.post("/sl-claim")
def claim_username_orders(
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Claim username-addressed inventory rows not yet bound to an SL avatar."""
    rows = (
        db.query(InRealmSLInventoryItem)
        .filter(
            InRealmSLInventoryItem.sl_username == identity.username,
            InRealmSLInventoryItem.sl_avatar_uuid.is_(None),
        )
        .with_for_update()
        .all()
    )
    for item in rows:
        item.sl_avatar_uuid = identity.avatar_uuid
    db.commit()
    return {"claimed": len(rows), "items": [_inventory_out(row) for row in rows]}


@router.get("/parcels/{parcel_uuid}/instances")
def list_parcel_instances(
    parcel_uuid: str,
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    parcel = _parcel_uuid(parcel_uuid)
    # Players must be able to load/render the parcel scene without build rights.
    # Server-authoritative build permission is reported alongside the scene
    # data; every write endpoint below still enforces _require_parcel_build_access.
    access = db.query(InRealmParcelAccess).filter(
        InRealmParcelAccess.parcel_uuid == parcel,
    ).one_or_none()
    can_build = _identity_can_build_on_parcel(access, identity.avatar_uuid)
    rows = (
        db.query(InRealmParcelInstance)
        .filter(InRealmParcelInstance.parcel_uuid == parcel)
        .order_by(InRealmParcelInstance.created_at.asc())
        .all()
    )
    return {
        "parcelUuid": parcel,
        "canBuild": can_build,
        "instances": [_instance_out(row, identity.avatar_uuid) for row in rows],
    }


@router.get("/parcels/{parcel_uuid}/build-permission")
def get_parcel_build_permission(
    parcel_uuid: str,
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    parcel = _parcel_uuid(parcel_uuid)
    access = db.query(InRealmParcelAccess).filter(
        InRealmParcelAccess.parcel_uuid == parcel,
    ).one_or_none()
    return {
        "parcelUuid": parcel,
        "canBuild": _identity_can_build_on_parcel(access, identity.avatar_uuid),
        # managed == False means this parcel is not provisioned for InRealm:
        # Viewers must keep their native offline/SL building entitlement there
        # instead of treating absence of an ACL row as a Player-mode denial.
        "managed": access is not None,
    }


@router.post("/parcels/{parcel_uuid}/instances", status_code=status.HTTP_201_CREATED)
def create_parcel_instance(
    parcel_uuid: str,
    body: ParcelInstanceCreate,
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    parcel = _parcel_uuid(parcel_uuid)
    _require_parcel_build_access(db, parcel, identity)
    item = (
        db.query(InRealmSLInventoryItem)
        .filter(
            InRealmSLInventoryItem.id == body.inventory_item_id,
            InRealmSLInventoryItem.sl_avatar_uuid == identity.avatar_uuid,
        )
        .one_or_none()
    )
    if item is None:
        raise HTTPException(status_code=404, detail="Inventory item not found")
    row = InRealmParcelInstance(
        id=new_opaque_id("ins_", 18),
        parcel_uuid=parcel,
        owner_avatar_uuid=identity.avatar_uuid,
        inventory_item_id=item.id,
        asset_id=item.asset_id,
        asset_url=item.asset_url,
        name=item.name,
        allow_copy=item.allow_copy,
        position_json=json.dumps(body.position),
        rotation_json=json.dumps(body.rotation),
        scale_json=json.dumps(body.scale),
    )
    item.deployed_count += 1
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"instance": _instance_out(row)}


@router.post("/parcels/{parcel_uuid}/instances/{instance_id}/copy", status_code=status.HTTP_201_CREATED)
def copy_parcel_instance(
    parcel_uuid: str,
    instance_id: str,
    body: CopyInstanceIn,
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    parcel = _parcel_uuid(parcel_uuid)
    _require_parcel_build_access(db, parcel, identity)
    source = (
        db.query(InRealmParcelInstance)
        .filter(
            InRealmParcelInstance.id == instance_id,
            InRealmParcelInstance.parcel_uuid == parcel,
            InRealmParcelInstance.owner_avatar_uuid == identity.avatar_uuid,
        )
        .one_or_none()
    )
    if source is None:
        raise HTTPException(status_code=404, detail="Instance not found")
    if not source.allow_copy:
        raise HTTPException(status_code=403, detail="This inventory item does not allow copying")
    position = json.loads(source.position_json)
    copied_position = [float(position[i]) + float(body.offset[i]) for i in range(3)]
    duplicate = InRealmParcelInstance(
        id=new_opaque_id("ins_", 18),
        parcel_uuid=parcel,
        owner_avatar_uuid=identity.avatar_uuid,
        inventory_item_id=source.inventory_item_id,
        asset_id=source.asset_id,
        asset_url=source.asset_url,
        name=source.name,
        allow_copy=source.allow_copy,
        position_json=json.dumps(copied_position),
        rotation_json=source.rotation_json,
        scale_json=source.scale_json,
    )
    item = db.query(InRealmSLInventoryItem).filter(InRealmSLInventoryItem.id == source.inventory_item_id).one_or_none()
    if item:
        item.deployed_count += 1
    db.add(duplicate)
    db.commit()
    db.refresh(duplicate)
    return {"instance": _instance_out(duplicate)}


@router.post("/parcels/{parcel_uuid}/instances/{instance_id}/transform")
@router.patch("/parcels/{parcel_uuid}/instances/{instance_id}")
def update_parcel_instance(
    parcel_uuid: str,
    instance_id: str,
    body: ParcelInstanceUpdate,
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    parcel = _parcel_uuid(parcel_uuid)
    _require_parcel_build_access(db, parcel, identity)
    row = (
        db.query(InRealmParcelInstance)
        .filter(
            InRealmParcelInstance.id == instance_id,
            InRealmParcelInstance.parcel_uuid == parcel,
            InRealmParcelInstance.owner_avatar_uuid == identity.avatar_uuid,
        )
        .one_or_none()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Instance not found")
    for field, column in (("position", "position_json"), ("rotation", "rotation_json"), ("scale", "scale_json")):
        value = getattr(body, field)
        if value is not None:
            setattr(row, column, json.dumps(value))
    row.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(row)
    return {"instance": _instance_out(row)}


@router.delete(
    "/parcels/{parcel_uuid}/instances/{instance_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
def delete_parcel_instance(
    parcel_uuid: str,
    instance_id: str,
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
):
    parcel = _parcel_uuid(parcel_uuid)
    _require_parcel_build_access(db, parcel, identity)
    row = (
        db.query(InRealmParcelInstance)
        .filter(
            InRealmParcelInstance.id == instance_id,
            InRealmParcelInstance.parcel_uuid == parcel,
            InRealmParcelInstance.owner_avatar_uuid == identity.avatar_uuid,
        )
        .one_or_none()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Instance not found")
    item = db.query(InRealmSLInventoryItem).filter(InRealmSLInventoryItem.id == row.inventory_item_id).one_or_none()
    if item:
        item.deployed_count = max(0, item.deployed_count - 1)
    db.delete(row)
    db.commit()


@router.delete("/parcels/{parcel_uuid}/instances")
def delete_owned_item_instances(
    parcel_uuid: str,
    owned_item_id: str = Query(min_length=1, max_length=64),
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
) -> dict[str, int]:
    parcel = _parcel_uuid(parcel_uuid)
    _require_parcel_build_access(db, parcel, identity)
    rows = (
        db.query(InRealmParcelInstance)
        .filter(
            InRealmParcelInstance.parcel_uuid == parcel,
            InRealmParcelInstance.inventory_item_id == owned_item_id,
            InRealmParcelInstance.owner_avatar_uuid == identity.avatar_uuid,
        )
        .all()
    )
    count = len(rows)
    for row in rows:
        db.delete(row)
    item = (
        db.query(InRealmSLInventoryItem)
        .filter(
            InRealmSLInventoryItem.id == owned_item_id,
            InRealmSLInventoryItem.sl_avatar_uuid == identity.avatar_uuid,
        )
        .one_or_none()
    )
    if item:
        item.deployed_count = max(0, item.deployed_count - count)
    db.commit()
    return {"deleted": count}
