"""SL-linked InRealm inventory and parcel instance API.

SL identity is asserted by the viewer and integrity-protected with a server-side
HMAC secret. This is not a substitute for a Linden Lab identity-verification API.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import uuid
from urllib.parse import urlsplit
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field, HttpUrl
from sqlalchemy.orm import Session

from ..config import APP_ENV, ASSET_ALLOWED_HOSTS, INREALM_CHECKOUT_SECRET
from ..database import get_db
from ..models import (
    GatewayCredential,
    InRealmParcelAccess,
    InRealmParcelInstance,
    InRealmSceneAllowedAvatar,
    InRealmSLInventoryItem,
    RegionBinding,
    RegionOwnerGrant,
    Scene,
    SceneAvatarGrant,
)
from ..security import SLIdentity, hash_token, require_owner, require_sl_avatar, new_opaque_id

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


def _normalize_region_corner(value: str) -> tuple[float, float, float] | str:
    raw = (value or "").strip()
    if not raw:
        return ""
    try:
        parts = raw.strip("<>").split(",")
        if len(parts) != 3:
            return raw.casefold()
        return tuple(round(float(part.strip()), 3) for part in parts)
    except ValueError:
        return raw.casefold()


def _active_region_binding_candidates_for_parcel(db: Session, parcel_uuid: str) -> list[RegionBinding]:
    return db.query(RegionBinding).filter(
        RegionBinding.parcel_id.in_([parcel_uuid, ""]),
        RegionBinding.enabled.is_(True),
    ).all()


def _select_region_binding_for_context(
    candidates: list[RegionBinding],
    region_name: str,
    region_corner: str,
) -> RegionBinding | None:
    requested_name = (region_name or "").strip().casefold()
    if not requested_name:
        return None
    requested_corner = _normalize_region_corner(region_corner)
    matches: list[tuple[int, int, int, RegionBinding]] = []
    for candidate in candidates:
        candidate_name = (candidate.region_name or "").strip()
        if not candidate_name or candidate_name.casefold() != requested_name:
            continue
        candidate_corner = (candidate.region_corner or "").strip()
        if candidate_corner and _normalize_region_corner(candidate_corner) != requested_corner:
            continue
        # Prefer parcel-specific deployment over region-wide, then exact
        # region-corner data, then the newest row within that same scope.
        matches.append((int(bool(candidate.parcel_id)), int(bool(candidate_corner)), candidate.id, candidate))
    if not matches:
        return None
    return max(matches, key=lambda item: (item[0], item[1], item[2]))[3]


def _active_region_binding_for_parcel_context(
    db: Session,
    parcel_uuid: str,
    region_name: str,
    region_corner: str,
) -> RegionBinding | None:
    return _select_region_binding_for_context(
        _active_region_binding_candidates_for_parcel(db, parcel_uuid),
        region_name,
        region_corner,
    )


def _active_parcel_bindings(db: Session, parcel_uuid: str) -> list[RegionBinding]:
    return db.query(RegionBinding).filter(
        RegionBinding.parcel_id == parcel_uuid,
        RegionBinding.enabled.is_(True),
    ).order_by(RegionBinding.id.desc()).all()


def _unambiguous_parcel_binding(bindings: list[RegionBinding]) -> RegionBinding | None:
    if not bindings:
        return None
    # A parcel-level API has no scene id. If active deployments map the same
    # parcel to different region scopes, do not guess which region-owner grant
    # applies. Parcel owner/builders remain independently authorized.
    scopes = {(item.region_name.strip(), (item.region_corner or "").strip()) for item in bindings}
    if len(scopes) != 1:
        return None
    return bindings[0]


def _active_parcel_binding(db: Session, parcel_uuid: str) -> RegionBinding | None:
    return _unambiguous_parcel_binding(_active_parcel_bindings(db, parcel_uuid))


def _has_region_owner_grant(
    db: Session,
    identity: SLIdentity,
    binding: RegionBinding | None,
) -> bool:
    if binding is None or not binding.region_name:
        return False
    grant = db.query(RegionOwnerGrant).filter(
        RegionOwnerGrant.avatar_uuid == identity.avatar_uuid,
        RegionOwnerGrant.region_name == binding.region_name,
        RegionOwnerGrant.region_corner == (binding.region_corner or "").strip(),
        RegionOwnerGrant.enabled.is_(True),
    ).one_or_none()
    return grant is not None


def _parcel_builder_avatar_uuids(access: InRealmParcelAccess) -> set[str]:
    try:
        values = json.loads(access.builder_avatar_uuids_json or "[]")
    except (TypeError, ValueError):
        return set()
    if not isinstance(values, list):
        return set()
    return {value.strip().casefold() for value in values if isinstance(value, str) and value.strip()}


def _require_parcel_build_access(
    db: Session,
    parcel_uuid: str,
    identity: SLIdentity,
    binding: RegionBinding | None = None,
) -> InRealmParcelAccess | None:
    access = db.query(InRealmParcelAccess).filter(
        InRealmParcelAccess.parcel_uuid == parcel_uuid,
        InRealmParcelAccess.enabled.is_(True),
    ).one_or_none()
    if access is not None:
        builders = _parcel_builder_avatar_uuids(access)
        owner_uuid = (access.parcel_owner_avatar_uuid or "").strip().casefold()
        if identity.avatar_uuid.casefold() == owner_uuid or identity.avatar_uuid.casefold() in builders:
            return access

    # Region Owner authority is scoped to a live RegionBinding and its exact
    # region name/corner. It never comes from client-supplied region headers.
    effective_binding = binding if binding is not None else _active_parcel_binding(db, parcel_uuid)
    if _has_region_owner_grant(db, identity, effective_binding):
        return access
    raise HTTPException(status_code=403, detail="Avatar does not have build permission on this parcel")


def _resolve_scene_region_binding(
    db: Session,
    scene_id: str,
    region_name: str,
    region_corner: str,
    parcel_uuid: str,
) -> RegionBinding | None:
    candidates = db.query(RegionBinding).filter(
        RegionBinding.scene_id == scene_id,
        RegionBinding.region_name == region_name,
        RegionBinding.enabled.is_(True),
    ).order_by(RegionBinding.id.desc()).all()
    if not candidates:
        return None
    requested_corner = _normalize_region_corner(region_corner)
    requested_parcel = (parcel_uuid or "").strip().casefold()
    if region_corner.strip():
        matches = [
            item for item in candidates
            if not (item.region_corner or "").strip()
            or _normalize_region_corner(item.region_corner) == requested_corner
        ]
    else:
        # Older clients may omit the corner. Permit only a single unambiguous
        # region scope; never select a different deployment by recency alone.
        scopes = {_normalize_region_corner(item.region_corner or "") for item in candidates}
        if len(scopes) != 1:
            return None
        matches = candidates
    if requested_parcel:
        matches = [
            item for item in matches
            if not (item.parcel_id or "").strip()
            or (item.parcel_id or "").strip().casefold() == requested_parcel
        ]
    else:
        # A missing parcel identifier cannot choose between deployments of
        # the same scene in one region that target different parcels.
        parcel_scopes = {(item.parcel_id or "").strip().casefold() for item in matches}
        if len(parcel_scopes) != 1:
            return None
    if not matches:
        return None
    return max(
        matches,
        key=lambda item: (
            int(bool((item.parcel_id or "").strip())),
            int(bool((item.region_corner or "").strip())),
            item.id,
        ),
    )


def _require_scene_binding_build_access(
    db: Session,
    binding: RegionBinding | None,
    identity: SLIdentity,
) -> None:
    """Require Full Mode authority for any shared scene placement/environment write."""
    if binding is None:
        raise HTTPException(status_code=403, detail="Full Mode requires an active InRealm parcel or region binding")
    parcel_uuid = (binding.parcel_id or "").strip()
    if parcel_uuid:
        _require_parcel_build_access(db, _parcel_uuid(parcel_uuid), identity, binding=binding)
        return
    if not _has_region_owner_grant(db, identity, binding):
        raise HTTPException(status_code=403, detail="Avatar does not have Full Mode permission for this region")


def _require_parcel_context_build_access(
    db: Session,
    parcel_uuid: str,
    identity: SLIdentity,
    region_name: str,
    region_corner: str,
) -> None:
    """Authorize parcel-instance writes against the exact active region/parcel deployment."""
    name = (region_name or "").strip()
    corner = (region_corner or "").strip()
    if not name or not corner:
        raise HTTPException(status_code=403, detail="Full Mode requires the current Viewer region name and corner")
    candidates = _active_region_binding_candidates_for_parcel(db, parcel_uuid)
    binding = _select_region_binding_for_context(candidates, name, corner)
    if binding is not None:
        _require_scene_binding_build_access(db, binding, identity)
        return
    # A binding exists for this parcel or this region, but not for the exact
    # Viewer context. Never fall back to a parcel ACL when deployment context
    # is stale, ambiguous, or belongs to a different region corner.
    same_region = [item for item in candidates if (item.region_name or "").strip().casefold() == name.casefold()]
    active_parcel_bindings = _active_parcel_bindings(db, parcel_uuid)
    if same_region or active_parcel_bindings:
        raise HTTPException(status_code=403, detail="No unambiguous active InRealm binding for this parcel and region context")
    _require_parcel_build_access(db, parcel_uuid, identity)


@router.get("/parcels/{parcel_uuid}/build-permission")
def get_parcel_build_permission(
    parcel_uuid: str,
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
    region_name: str = Query(default="", max_length=128),
    region_corner: str = Query(default="", max_length=128),
) -> dict[str, Any]:
    """Return the authenticated avatar's build permission for an InRealm parcel.

    A missing ACL means the parcel is not managed by this InRealm ACL system;
    a disabled ACL remains managed but denies Creator mode. Mutating endpoints
    continue to enforce the ACL independently.
    """
    parcel = _parcel_uuid(parcel_uuid)
    access = db.query(InRealmParcelAccess).filter(
        InRealmParcelAccess.parcel_uuid == parcel,
    ).one_or_none()
    active_bindings = _active_parcel_bindings(db, parcel)
    binding = _unambiguous_parcel_binding(active_bindings)
    binding_context_mismatch = False
    if binding is not None and region_name.strip():
        if binding.region_name.strip().casefold() != region_name.strip().casefold():
            binding = None
            binding_context_mismatch = True
        elif region_corner.strip() and (binding.region_corner or "").strip() and _normalize_region_corner(binding.region_corner) != _normalize_region_corner(region_corner):
            binding = None
            binding_context_mismatch = True
    if binding is None:
        # Region-wide bindings may intentionally omit parcel_id. Resolve them
        # only against the exact Viewer region/corner, never by region name alone.
        binding = _active_region_binding_for_parcel_context(db, parcel, region_name, region_corner)
        if binding is None and active_bindings and region_name.strip():
            binding_context_mismatch = True
    region_owner = _has_region_owner_grant(db, identity, binding)
    # A region-wide binding (empty parcel_id) is not controlled by an ACL for
    # one parcel inside that region. Only the exact region-owner grant can
    # authorize Full Mode against that shared deployment.
    region_wide_binding = binding is not None and not (binding.parcel_id or "").strip()
    builders = _parcel_builder_avatar_uuids(access) if access is not None else set()
    owner_uuid = (access.parcel_owner_avatar_uuid or "").strip().casefold() if access is not None else ""
    parcel_owner = bool(not region_wide_binding and not binding_context_mismatch and access and access.enabled and identity.avatar_uuid.casefold() == owner_uuid)
    builder = bool(not region_wide_binding and not binding_context_mismatch and access and access.enabled and identity.avatar_uuid.casefold() in builders)
    can_build = bool(region_owner or parcel_owner or builder)
    # Ambiguous or region-wide active bindings are still managed; they must
    # never silently open Full Mode when no parcel ACL row exists.
    managed = bool(access is not None or active_bindings or binding is not None)
    role = "region_owner" if region_owner else "parcel_owner" if parcel_owner else "builder" if builder else "player"
    return {
        "parcelUuid": parcel,
        "managed": managed,
        "canBuild": can_build,
        "role": role,
        "scope": "region" if region_owner else "parcel" if parcel_owner or builder else "none",
    }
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


@router.put("/region-owner/parcels/{parcel_uuid}/access")
def region_owner_set_parcel_access(
    parcel_uuid: str,
    body: ParcelAccessUpdate,
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Region Owner may manage ACLs only inside a server-bound region grant."""
    parcel = _parcel_uuid(parcel_uuid)
    binding = _active_parcel_binding(db, parcel)
    if not _has_region_owner_grant(db, identity, binding):
        raise HTTPException(status_code=403, detail="Avatar is not a Region Owner for this bound region")
    parcel_owner = _normalize_avatar_uuid(body.parcel_owner_avatar_uuid)
    builders = sorted({_normalize_avatar_uuid(value) for value in body.builder_avatar_uuids})
    access = db.query(InRealmParcelAccess).filter(
        InRealmParcelAccess.parcel_uuid == parcel,
    ).one_or_none()
    if access is None:
        access = InRealmParcelAccess(
            parcel_uuid=parcel,
            manager_owner_id=f"region-owner:{identity.avatar_uuid}",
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
        "managedBy": "region_owner",
        "regionName": binding.region_name,
        "regionCorner": binding.region_corner,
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
    region_name: str = Field(min_length=1, max_length=128)
    region_corner: str = Field(min_length=1, max_length=128)
    position: list[float] = Field(default_factory=lambda: [0.0, 0.0, 0.0], min_length=3, max_length=3)
    rotation: list[float] = Field(default_factory=lambda: [0.0, 0.0, 0.0], min_length=3, max_length=3)
    scale: list[float] = Field(default_factory=lambda: [1.0, 1.0, 1.0], min_length=3, max_length=3)


class ParcelInstanceUpdate(BaseModel):
    region_name: str = Field(min_length=1, max_length=128)
    region_corner: str = Field(min_length=1, max_length=128)
    position: list[float] | None = Field(default=None, min_length=3, max_length=3)
    rotation: list[float] | None = Field(default=None, min_length=3, max_length=3)
    scale: list[float] | None = Field(default=None, min_length=3, max_length=3)


class CopyInstanceIn(BaseModel):
    region_name: str = Field(min_length=1, max_length=128)
    region_corner: str = Field(min_length=1, max_length=128)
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
    # Viewing deployed scene content is a Player capability, not a build grant.
    # Only expose instances while the parcel has a live InRealm deployment;
    # _instance_out strips copy/modify ownership for non-owners. Keep the build
    # ACL on every mutating endpoint below.
    binding = _active_parcel_binding(db, parcel)
    if binding is None:
        return {"parcelUuid": parcel, "instances": []}
    scene = db.query(Scene).filter(
        Scene.id == binding.scene_id,
        Scene.status == "published",
    ).one_or_none()
    if scene is None:
        return {"parcelUuid": parcel, "instances": []}
    rows = (
        db.query(InRealmParcelInstance)
        .filter(InRealmParcelInstance.parcel_uuid == parcel)
        .order_by(InRealmParcelInstance.created_at.asc())
        .all()
    )
    return {"parcelUuid": parcel, "instances": [_instance_out(row, identity.avatar_uuid) for row in rows]}


@router.post("/parcels/{parcel_uuid}/instances", status_code=status.HTTP_201_CREATED)
def create_parcel_instance(
    parcel_uuid: str,
    body: ParcelInstanceCreate,
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    parcel = _parcel_uuid(parcel_uuid)
    _require_parcel_context_build_access(db, parcel, identity, body.region_name, body.region_corner)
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
    _require_parcel_context_build_access(db, parcel, identity, body.region_name, body.region_corner)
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
    _require_parcel_context_build_access(db, parcel, identity, body.region_name, body.region_corner)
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


@router.delete("/parcels/{parcel_uuid}/instances/{instance_id}", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
def delete_parcel_instance(
    parcel_uuid: str,
    instance_id: str,
    region_name: str = Query(min_length=1, max_length=128),
    region_corner: str = Query(min_length=1, max_length=128),
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
) -> Response:
    parcel = _parcel_uuid(parcel_uuid)
    _require_parcel_context_build_access(db, parcel, identity, region_name, region_corner)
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
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/parcels/{parcel_uuid}/instances")
def delete_owned_item_instances(
    parcel_uuid: str,
    owned_item_id: str = Query(min_length=1, max_length=64),
    region_name: str = Query(min_length=1, max_length=128),
    region_corner: str = Query(min_length=1, max_length=128),
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
) -> dict[str, int]:
    parcel = _parcel_uuid(parcel_uuid)
    _require_parcel_context_build_access(db, parcel, identity, region_name, region_corner)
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


class RezSceneRequest(BaseModel):
    region_name: str = Field(min_length=1, max_length=128)
    parcel_uuid: str = Field(default="", max_length=128)
    region_corner: str = Field(default="", max_length=128)
    anchor_x: float = 0.0
    anchor_y: float = 0.0
    anchor_z: float = 0.0
    placement_mode: str = Field(default="parcel_center", max_length=32)
    rotation_yaw_deg: float = 0.0
    elevation_mode: str = Field(default="parcel_ground", max_length=32)
    fixed_altitude_m: float | None = None
    hide_outside_parcel: bool = True


def _avatar_gateway_id(db: Session, identity: SLIdentity) -> str:
    """Resolve or auto-provision an internal gateway row for the avatar so users never enter tokens."""
    owner_key = f"avatar:{identity.avatar_uuid}"
    existing = (
        db.query(GatewayCredential)
        .filter(GatewayCredential.owner_id == owner_key, GatewayCredential.revoked.is_(False))
        .order_by(GatewayCredential.created_at.asc())
        .first()
    )
    if existing is not None:
        return existing.id
    gw_id = f"gw_av_{hashlib.sha256(identity.avatar_uuid.encode('utf-8')).hexdigest()[:16]}"
    by_id = db.query(GatewayCredential).filter(GatewayCredential.id == gw_id).one_or_none()
    if by_id is not None:
        return by_id.id
    placeholder_hash = hash_token(f"avatar-auto:{identity.avatar_uuid}:{new_opaque_id('gw_')}")
    gw = GatewayCredential(
        id=gw_id,
        owner_id=owner_key,
        token_hash=placeholder_hash,
        label=f"Avatar: {identity.username or identity.avatar_uuid}",
        revoked=False,
    )
    db.add(gw)
    db.flush()
    return gw.id


def _binding_summary(b: RegionBinding) -> dict[str, Any]:
    return {
        "id": b.id,
        "gateway_id": b.gateway_id,
        "scene_id": b.scene_id,
        "region_name": b.region_name,
        "region_corner": b.region_corner,
        "parcel_id": b.parcel_id,
        "anchor_x": b.anchor_x,
        "anchor_y": b.anchor_y,
        "anchor_z": b.anchor_z,
        "placement_mode": b.placement_mode or "parcel_center",
        "rotation_yaw_deg": b.rotation_yaw_deg or 0.0,
        "elevation_mode": b.elevation_mode or "parcel_ground",
        "fixed_altitude_m": b.fixed_altitude_m,
        "hide_outside_parcel": bool(b.hide_outside_parcel),
        "enabled": bool(b.enabled),
    }


def _normalize_avatar_name(raw: str) -> str:
    name = " ".join((raw or "").strip().lower().split())
    if name.endswith(" resident"):
        name = name[: -len(" resident")].strip()
    return name


def _allowed_scene_avatars(db: Session) -> set[str]:
    raw = os.getenv("INREALM_SCENE_ALLOWED_AVATARS", "")
    allowed = {_normalize_avatar_name(item) for item in raw.split(",") if _normalize_avatar_name(item)}
    rows = db.query(InRealmSceneAllowedAvatar.avatar_name).all()
    for (name,) in rows:
        norm = _normalize_avatar_name(name)
        if norm:
            allowed.add(norm)
    return allowed


def _avatar_is_authorized_for_scenes(db: Session, identity: SLIdentity) -> bool:
    allowed = _allowed_scene_avatars(db)
    if not allowed:
        return True
    return _normalize_avatar_name(identity.username) in allowed


def _require_scene_rez_avatar(db: Session, identity: SLIdentity) -> None:
    if not _avatar_is_authorized_for_scenes(db, identity):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Avatar '{identity.username or identity.avatar_uuid}' is not authorized to use or rez scenes",
        )


class SceneAllowedAvatarCreate(BaseModel):
    avatar_name: str = Field(min_length=1, max_length=128)
    label: str = Field(default="", max_length=128)
    price_linden_per_week_scene: int = Field(default=65, ge=0, le=1000000)
    max_concurrent_scenes: int = Field(default=1, ge=1, le=1000)
    paid_balance_linden: int = Field(default=0, ge=-1000000, le=10000000)
    auto_bill_enabled: bool = True


class SceneUserTopupRequest(BaseModel):
    amount_linden: int = Field(gt=0, le=10000000)


def _scene_user_to_dict(r: InRealmSceneAllowedAvatar) -> dict[str, Any]:
    price = max(0, int(r.price_linden_per_week_scene or 0))
    scenes = max(1, int(r.max_concurrent_scenes or 1))
    weekly_cost = price * scenes
    balance = int(r.paid_balance_linden or 0)
    next_bill = (r.last_billed_at + timedelta(days=7)) if r.last_billed_at else None
    if balance < 0:
        status_label = "overdue"
    elif weekly_cost > 0 and balance < weekly_cost:
        status_label = "low_balance"
    else:
        status_label = "active"
    return {
        "avatar_name": r.avatar_name,
        "label": r.label or "",
        "source": "database",
        "price_linden_per_week_scene": price,
        "max_concurrent_scenes": scenes,
        "weekly_cost_linden": weekly_cost,
        "paid_balance_linden": balance,
        "auto_bill_enabled": bool(r.auto_bill_enabled),
        "last_billed_at": r.last_billed_at.isoformat() if r.last_billed_at else None,
        "next_bill_at": next_bill.isoformat() if next_bill else None,
        "billing_status": status_label,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


def _apply_due_billing_for_row(r: InRealmSceneAllowedAvatar, now: datetime) -> int:
    """Deduct weekly fee if auto_bill_enabled and due (>=7 days since last_billed_at, or never billed).

    Returns the amount deducted (0 if not due).
    """
    if not r.auto_bill_enabled:
        return 0
    weekly_cost = max(0, int(r.price_linden_per_week_scene or 0)) * max(1, int(r.max_concurrent_scenes or 1))
    if weekly_cost <= 0:
        return 0
    last = r.last_billed_at
    if last is not None and last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    if last is not None and (now - last) < timedelta(days=7):
        return 0
    r.paid_balance_linden = int(r.paid_balance_linden or 0) - weekly_cost
    r.last_billed_at = now
    return weekly_cost


@router.get("/owner/scene-users")
def owner_list_scene_users(
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """List database-managed and env-configured SL avatars authorized to use/rez scenes."""
    rows = (
        db.query(InRealmSceneAllowedAvatar)
        .order_by(InRealmSceneAllowedAvatar.avatar_name.asc())
        .all()
    )
    env_raw = os.getenv("INREALM_SCENE_ALLOWED_AVATARS", "")
    env_avatars = sorted({_normalize_avatar_name(item) for item in env_raw.split(",") if _normalize_avatar_name(item)})
    return {
        "owner_id": owner_id,
        "users": [_scene_user_to_dict(r) for r in rows],
        "env_users": env_avatars,
    }


@router.post("/owner/scene-users", status_code=201)
def owner_add_scene_user(
    body: SceneAllowedAvatarCreate,
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Add or update an SL avatar name and its L$/week billing settings in the database."""
    norm = _normalize_avatar_name(body.avatar_name)
    if not norm:
        raise HTTPException(status_code=422, detail="Avatar name cannot be empty")
    row = db.query(InRealmSceneAllowedAvatar).filter(InRealmSceneAllowedAvatar.avatar_name == norm).one_or_none()
    if row is None:
        row = InRealmSceneAllowedAvatar(
            avatar_name=norm,
            label=(body.label or "").strip(),
            price_linden_per_week_scene=body.price_linden_per_week_scene,
            max_concurrent_scenes=body.max_concurrent_scenes,
            paid_balance_linden=body.paid_balance_linden,
            auto_bill_enabled=body.auto_bill_enabled,
        )
        db.add(row)
    else:
        row.label = (body.label or "").strip()
        row.price_linden_per_week_scene = body.price_linden_per_week_scene
        row.max_concurrent_scenes = body.max_concurrent_scenes
        row.paid_balance_linden = body.paid_balance_linden
        row.auto_bill_enabled = body.auto_bill_enabled
    db.commit()
    db.refresh(row)
    return _scene_user_to_dict(row)


@router.post("/owner/scene-users/{avatar_name}/topup")
def owner_topup_scene_user(
    avatar_name: str,
    body: SceneUserTopupRequest,
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Record a Linden Dollar (L$) payment for a scene user."""
    norm = _normalize_avatar_name(avatar_name)
    row = db.query(InRealmSceneAllowedAvatar).filter(InRealmSceneAllowedAvatar.avatar_name == norm).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Scene user not found")
    row.paid_balance_linden = int(row.paid_balance_linden or 0) + int(body.amount_linden)
    db.commit()
    db.refresh(row)
    return _scene_user_to_dict(row)


@router.post("/owner/scene-users/run-billing")
def owner_run_scene_user_billing(
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Run idempotent weekly auto-billing for all due scene users."""
    now = datetime.now(timezone.utc)
    rows = db.query(InRealmSceneAllowedAvatar).all()
    charged: list[dict[str, Any]] = []
    total_charged = 0
    for r in rows:
        amount = _apply_due_billing_for_row(r, now)
        if amount > 0:
            total_charged += amount
            charged.append({
                "avatar_name": r.avatar_name,
                "amount_linden": amount,
                "paid_balance_linden": r.paid_balance_linden,
            })
    if charged:
        db.commit()
    return {
        "charged_count": len(charged),
        "total_charged_linden": total_charged,
        "charged": charged,
    }


@router.delete("/owner/scene-users/{avatar_name}", status_code=204, response_class=Response)
def owner_delete_scene_user(
    avatar_name: str,
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> Response:
    """Remove an SL avatar name from the database scene allowlist."""
    norm = _normalize_avatar_name(avatar_name)
    row = db.query(InRealmSceneAllowedAvatar).filter(InRealmSceneAllowedAvatar.avatar_name == norm).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Scene user not found")
    db.delete(row)
    db.commit()
    return Response(status_code=204)


@router.get("/scenes")
def list_rezzable_scenes(
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """List scenes this avatar can rez, including any currently active parcel binding (no token input)."""
    authorized = _avatar_is_authorized_for_scenes(db, identity)
    items = []
    if authorized:
        scenes = db.query(Scene).filter(Scene.status == "published", Scene.visibility == "public").order_by(Scene.updated_at.desc()).all()
        for s in scenes:
            active = (
                db.query(RegionBinding)
                .filter(RegionBinding.scene_id == s.id, RegionBinding.enabled.is_(True))
                .order_by(RegionBinding.id.desc())
                .first()
            )
            items.append({
                "scene_id": s.id,
                "title": s.title,
                "description": s.description,
                "current_revision": s.current_revision,
                "active_binding": _binding_summary(active) if active else None,
            })
    return {
        "avatar_uuid": identity.avatar_uuid,
        "avatar_name": identity.username,
        "authorized": authorized,
        "scenes": items,
    }


@router.post("/scenes/{scene_id}/rez")
def rez_scene_for_avatar(
    scene_id: str,
    body: RezSceneRequest,
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Rez a scene at a new region/parcel using avatar identity only, auto-unbinding any previous parcel."""
    _require_scene_rez_avatar(db, identity)
    scene = db.query(Scene).filter(Scene.id == scene_id, Scene.status == "published").one_or_none()
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found or not published")
    if scene.visibility in {"private", "unlisted"}:
        grant = db.query(SceneAvatarGrant).filter(
            SceneAvatarGrant.scene_id == scene.id,
            SceneAvatarGrant.avatar_uuid == identity.avatar_uuid,
            SceneAvatarGrant.enabled.is_(True),
        ).one_or_none()
        if grant is None:
            raise HTTPException(
                status_code=403,
                detail="This non-public scene requires an active scene-specific avatar grant",
            )

    target_region = body.region_name.strip()
    target_parcel = body.parcel_uuid.strip()
    if target_parcel:
        target_parcel = _parcel_uuid(target_parcel)
        _require_parcel_build_access(db, target_parcel, identity)

    gw_id = _avatar_gateway_id(db, identity)

    # Atomically disable any previous active binding for this scene on a different region/parcel.
    existing_rows = db.query(RegionBinding).filter(RegionBinding.scene_id == scene.id).all()
    unbound: list[dict[str, Any]] = []
    target_row: RegionBinding | None = None
    for row in existing_rows:
        same_target = (
            (row.region_name or "").strip().lower() == target_region.lower()
            and (row.parcel_id or "").strip().lower() == target_parcel.lower()
        )
        if same_target:
            target_row = row
        elif row.enabled:
            row.enabled = False
            unbound.append({
                "id": row.id,
                "region_name": row.region_name,
                "parcel_id": row.parcel_id,
            })

    if target_row is None:
        target_row = RegionBinding(
            gateway_id=gw_id,
            scene_id=scene.id,
            region_name=target_region,
            region_corner=body.region_corner.strip(),
            parcel_id=target_parcel,
            anchor_x=body.anchor_x,
            anchor_y=body.anchor_y,
            anchor_z=body.anchor_z,
            placement_mode=body.placement_mode,
            rotation_yaw_deg=body.rotation_yaw_deg,
            elevation_mode=body.elevation_mode,
            fixed_altitude_m=body.fixed_altitude_m,
            hide_outside_parcel=body.hide_outside_parcel,
            enabled=True,
        )
        db.add(target_row)
    else:
        target_row.gateway_id = gw_id
        target_row.region_corner = body.region_corner.strip()
        target_row.anchor_x = body.anchor_x
        target_row.anchor_y = body.anchor_y
        target_row.anchor_z = body.anchor_z
        target_row.placement_mode = body.placement_mode
        target_row.rotation_yaw_deg = body.rotation_yaw_deg
        target_row.elevation_mode = body.elevation_mode
        target_row.fixed_altitude_m = body.fixed_altitude_m
        target_row.hide_outside_parcel = body.hide_outside_parcel
        target_row.enabled = True

    db.commit()
    db.refresh(target_row)
    return {
        "scene_id": scene.id,
        "scene_title": scene.title,
        "avatar_name": identity.username,
        "avatar_uuid": identity.avatar_uuid,
        "binding": _binding_summary(target_row),
        "unbound_bindings": unbound,
    }


class SaveScenePlacementRequest(BaseModel):
    region_name: str = Field(min_length=1, max_length=128)
    region_corner: str = Field(default="", max_length=128)
    parcel_uuid: str = Field(default="", max_length=64)
    anchor_x: float | None = None
    anchor_y: float | None = None
    anchor_z: float | None = None
    rotation_yaw_deg: float | None = None
    audio_stream_url: str | None = Field(default=None, max_length=1024)
    env_settings: dict[str, Any] | None = None

@router.post("/scenes/{scene_id}/placement")
def save_scene_placement_and_env(
    scene_id: str,
    body: SaveScenePlacementRequest,
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Save shared scene placement/environment using the verified Viewer session and parcel Full Mode ACL."""
    scene = db.query(Scene).filter(Scene.id == scene_id).one_or_none()
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")

    updated_binding = None
    region_name = body.region_name.strip()
    region_corner = body.region_corner.strip()
    parcel_uuid = _parcel_uuid(body.parcel_uuid) if body.parcel_uuid.strip() else ""
    if not region_name:
        raise HTTPException(status_code=403, detail="Full Mode requires an exact active region binding")
    # Resolve the exact region corner when available; an omitted corner is
    # accepted only when all active deployments share one unambiguous scope.
    binding = _resolve_scene_region_binding(db, scene.id, region_name, region_corner, parcel_uuid)
    if binding is None:
        raise HTTPException(status_code=403, detail="No unambiguous active InRealm binding for this exact region/corner")
    # Scene-use/rez eligibility is not Full Mode. Shared placement and
    # environment writes require the current binding's parcel/region build ACL.
    _require_scene_binding_build_access(db, binding, identity)
    if binding is not None:
        if body.anchor_x is not None:
            binding.anchor_x = body.anchor_x
        if body.anchor_y is not None:
            binding.anchor_y = body.anchor_y
        if body.anchor_z is not None:
            binding.anchor_z = body.anchor_z
            binding.elevation_mode = "fixed_altitude"
            binding.fixed_altitude_m = body.anchor_z
            binding.placement_mode = "manual_anchor"
        if body.rotation_yaw_deg is not None:
            binding.rotation_yaw_deg = body.rotation_yaw_deg
        updated_binding = binding

    if (body.env_settings is not None or body.audio_stream_url is not None) and scene.current_revision >= 1:
        rev = (
            db.query(SceneRevision)
            .filter(
                SceneRevision.scene_id == scene.id,
                SceneRevision.revision_number == scene.current_revision,
            )
            .one_or_none()
        )
        if rev is not None:
            manifest = json.loads(rev.manifest_json or "{}")
            if body.env_settings is not None:
                manifest["env_settings"] = body.env_settings
            if body.audio_stream_url is not None:
                manifest["audio_stream_url"] = body.audio_stream_url
            rev.manifest_json = json.dumps(manifest, ensure_ascii=False)

    db.commit()
    if updated_binding is not None:
        db.refresh(updated_binding)
    return {
        "ok": True,
        "scene_id": scene.id,
        "avatar_name": identity.username,
        "binding": _binding_summary(updated_binding) if updated_binding else None,
    }
