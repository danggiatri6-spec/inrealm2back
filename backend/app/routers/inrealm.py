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

from fastapi import Header, APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile, status
from pydantic import BaseModel, Field, HttpUrl
from sqlalchemy.orm import Session

from ..config import APP_ENV, ASSET_ALLOWED_HOSTS, INREALM_CHECKOUT_SECRET, MAX_ASSET_BYTES
from ..database import get_db
from .. import storage
from ..models import (
    GatewayCredential,
    InRealmParcelAccess,
    InRealmParcelInstance,
    InRealmSceneAllowedAvatar,
    InRealmSLInventoryItem,
    RegionBinding,
    RegionOwnerGrant,
    RevisionAsset,
    Scene,
    SceneAvatarGrant,
    SceneRevision,
)
from ..security import SLIdentity, hash_token, require_owner, require_sl_avatar, require_sl_avatar_or_unsigned, new_opaque_id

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


def _active_region_binding_candidates_for_parcel(
    db: Session,
    parcel_uuid: str,
    region_name: str = "",
) -> list[RegionBinding]:
    query = db.query(RegionBinding).filter(
        RegionBinding.parcel_id.in_([parcel_uuid, ""]),
        RegionBinding.enabled.is_(True),
    )
    if region_name.strip():
        query = query.filter(RegionBinding.region_name.ilike(region_name.strip()))
    return query.all()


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
        _active_region_binding_candidates_for_parcel(db, parcel_uuid, region_name),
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
    candidates = _active_region_binding_candidates_for_parcel(db, parcel_uuid, name)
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
    region_name: str = Query(min_length=1, max_length=128),
    region_corner: str = Query(min_length=1, max_length=128),
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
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
    region_candidates = _active_region_binding_candidates_for_parcel(db, parcel, region_name)
    binding = _select_region_binding_for_context(region_candidates, region_name, region_corner)
    # Any active candidate for this parcel/region that does not match the
    # exact corner is stale or ambiguous and must not fall back to parcel ACL.
    binding_context_mismatch = bool((region_candidates or active_bindings) and binding is None)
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
    managed = bool(access is not None or active_bindings or region_candidates or binding is not None)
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
    confirm_extra_slot: bool = False
    avatar_z: float | None = None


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
    name = " ".join((raw or "").replace(".", " ").strip().lower().split())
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


def _get_allowed_avatar_row(db: Session, identity: SLIdentity) -> InRealmSceneAllowedAvatar | None:
    target = _normalize_avatar_name(identity.username)
    if not target:
        return None
    for row in db.query(InRealmSceneAllowedAvatar).all():
        if _normalize_avatar_name(row.avatar_name) == target:
            return row
    return None


TRIAL_DURATION_SEC = 15 * 60
TRIAL_WARNING_SEC = 60
TRIAL_COOLDOWN_SEC = 2 * 60 * 60


def _ensure_trial_table(db: Session) -> None:
    from sqlalchemy import text
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS inrealm_scene_trials (
            avatar_uuid VARCHAR(64) PRIMARY KEY,
            avatar_name VARCHAR(128) NOT NULL DEFAULT '',
            trial_started_at TIMESTAMP WITH TIME ZONE NOT NULL,
            trial_expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
            cooldown_until TIMESTAMP WITH TIME ZONE NOT NULL,
            active_binding_id INTEGER NULL
        )
    """))


def _avatar_is_paid(db: Session, identity: SLIdentity) -> bool:
    row = _get_allowed_avatar_row(db, identity)
    if row is not None and int(row.paid_balance_linden or 0) > 0:
        return True
    raw = os.getenv("INREALM_SCENE_ALLOWED_AVATARS", "")
    env_allowed = {_normalize_avatar_name(item) for item in raw.split(",") if _normalize_avatar_name(item)}
    if _normalize_avatar_name(identity.username) in env_allowed:
        return True
    return False


def _cleanup_expired_trials(db: Session) -> None:
    from sqlalchemy import text
    _ensure_trial_table(db)
    now = datetime.now(timezone.utc)
    rows = db.execute(
        text("SELECT avatar_uuid, active_binding_id FROM inrealm_scene_trials WHERE trial_expires_at <= :now AND active_binding_id IS NOT NULL"),
        {"now": now},
    ).fetchall()
    changed = False
    for av_uuid, binding_id in rows:
        if binding_id:
            b = db.query(RegionBinding).filter(RegionBinding.id == binding_id, RegionBinding.enabled.is_(True)).one_or_none()
            if b is not None:
                b.enabled = False
                changed = True
        db.execute(
            text("UPDATE inrealm_scene_trials SET active_binding_id = NULL WHERE avatar_uuid = :u"),
            {"u": av_uuid},
        )
        changed = True
    if changed:
        db.commit()


def _check_or_start_trial(db: Session, identity: SLIdentity, start_if_ready: bool) -> dict[str, Any]:
    """Return trial status for an unpaid avatar; optionally start a new 5-minute trial."""
    from sqlalchemy import text
    _ensure_trial_table(db)
    _cleanup_expired_trials(db)
    now = datetime.now(timezone.utc)
    row = db.execute(
        text("SELECT trial_started_at, trial_expires_at, cooldown_until, active_binding_id FROM inrealm_scene_trials WHERE avatar_uuid = :u"),
        {"u": identity.avatar_uuid},
    ).fetchone()

    def _aware(dt: Any) -> datetime:
        if isinstance(dt, str):
            dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt

    if row is not None:
        exp = _aware(row[1])
        cool = _aware(row[2])
        if now < exp:
            rem = max(0, int((exp - now).total_seconds()))
            return {
                "active": True,
                "in_cooldown": False,
                "remaining_sec": rem,
                "warn_1min": rem <= TRIAL_WARNING_SEC,
                "trial_expires_at": exp.isoformat(),
                "cooldown_until": cool.isoformat(),
            }
        if now < cool:
            wait_sec = max(0, int((cool - now).total_seconds()))
            return {
                "active": False,
                "in_cooldown": True,
                "remaining_sec": 0,
                "cooldown_remaining_sec": wait_sec,
                "warn_1min": False,
                "trial_expires_at": exp.isoformat(),
                "cooldown_until": cool.isoformat(),
            }

    if not start_if_ready:
        return {"active": False, "in_cooldown": False, "remaining_sec": 0, "warn_1min": False}

    exp = now + timedelta(seconds=TRIAL_DURATION_SEC)
    cool = exp + timedelta(seconds=TRIAL_COOLDOWN_SEC)
    db.execute(
        text("""
            INSERT INTO inrealm_scene_trials (avatar_uuid, avatar_name, trial_started_at, trial_expires_at, cooldown_until, active_binding_id)
            VALUES (:u, :n, :s, :e, :c, NULL)
            ON CONFLICT (avatar_uuid) DO UPDATE SET
                avatar_name = EXCLUDED.avatar_name,
                trial_started_at = EXCLUDED.trial_started_at,
                trial_expires_at = EXCLUDED.trial_expires_at,
                cooldown_until = EXCLUDED.cooldown_until,
                active_binding_id = NULL
        """),
        {"u": identity.avatar_uuid, "n": identity.username, "s": now, "e": exp, "c": cool},
    )
    db.commit()
    return {
        "active": True,
        "in_cooldown": False,
        "remaining_sec": TRIAL_DURATION_SEC,
        "warn_1min": False,
        "trial_expires_at": exp.isoformat(),
        "cooldown_until": cool.isoformat(),
    }


def _attach_trial_binding(db: Session, identity: SLIdentity, binding_id: int) -> None:
    from sqlalchemy import text
    _ensure_trial_table(db)
    db.execute(
        text("UPDATE inrealm_scene_trials SET active_binding_id = :b WHERE avatar_uuid = :u"),
        {"b": binding_id, "u": identity.avatar_uuid},
    )
    db.commit()


def _require_scene_rez_avatar(db: Session, identity: SLIdentity) -> None:
    if not _avatar_is_authorized_for_scenes(db, identity):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Avatar '{identity.username or identity.avatar_uuid}' is not authorized to use or rez scenes",
        )


class SceneAllowedAvatarCreate(BaseModel):
    avatar_name: str = Field(min_length=1, max_length=128)
    label: str = Field(default="", max_length=128)
    role: str = Field(default="user", pattern="^(user|creator)$")
    price_linden_per_week_scene: int = Field(default=65, ge=0, le=1000000)
    max_concurrent_scenes: int = Field(default=1, ge=1, le=1000)
    paid_balance_linden: int = Field(default=0, ge=-1000000, le=10000000)
    auto_bill_enabled: bool = True


class SceneUserRoleRequest(BaseModel):
    role: str = Field(pattern="^(user|creator)$")


def _ensure_scene_user_role_column(db: Session) -> None:
    """Safely add role column to inrealm_scene_allowed_avatars if missing (SQLite & PostgreSQL)."""
    from sqlalchemy import text
    dialect = db.bind.dialect.name if db.bind is not None else ""
    try:
        if dialect == "postgresql":
            db.execute(text("ALTER TABLE inrealm_scene_allowed_avatars ADD COLUMN IF NOT EXISTS role VARCHAR(32) NOT NULL DEFAULT 'user'"))
            db.commit()
        else:
            cols = {row[1] for row in db.execute(text("PRAGMA table_info(inrealm_scene_allowed_avatars)")).fetchall()}
            if "role" not in cols:
                db.execute(text("ALTER TABLE inrealm_scene_allowed_avatars ADD COLUMN role VARCHAR(32) NOT NULL DEFAULT 'user'"))
                db.commit()
    except Exception:
        db.rollback()


def _avatar_role(db: Session, identity: SLIdentity) -> str:
    _ensure_scene_user_role_column(db)
    norm = _normalize_avatar_name(identity.username or "")
    if not norm:
        return "user"
    row = db.query(InRealmSceneAllowedAvatar).filter(InRealmSceneAllowedAvatar.avatar_name == norm).one_or_none()
    if row is not None and (getattr(row, "role", "user") or "user").strip().lower() == "creator":
        return "creator"
    return "user"


class SceneUserTopupRequest(BaseModel):
    amount_linden: int = Field(gt=0, le=10000000)


def _scene_user_to_dict(
    r: InRealmSceneAllowedAvatar,
    active_bindings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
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
    bindings = active_bindings or []
    bound_parcel_count = len({((b["region_name"] or "").lower(), (b["parcel_id"] or "").lower()) for b in bindings})
    role = (getattr(r, "role", "user") or "user").strip().lower()
    if role not in ("user", "creator"):
        role = "user"
    overdue_days = 0
    if balance < 0 and r.last_billed_at is not None:
        last_dt = r.last_billed_at if r.last_billed_at.tzinfo is not None else r.last_billed_at.replace(tzinfo=timezone.utc)
        overdue_days = max(0, (datetime.now(timezone.utc) - (last_dt + timedelta(days=7))).days)
    purge_eligible = balance < 0 and overdue_days >= 30
    return {
        "avatar_name": r.avatar_name,
        "label": r.label or "",
        "role": role,
        "is_creator": role == "creator",
        "source": "database",
        "price_linden_per_week_scene": price,
        "max_concurrent_scenes": scenes,
        "weekly_cost_linden": weekly_cost,
        "paid_balance_linden": balance,
        "auto_bill_enabled": bool(r.auto_bill_enabled),
        "last_billed_at": r.last_billed_at.isoformat() if r.last_billed_at else None,
        "next_bill_at": next_bill.isoformat() if next_bill else None,
        "billing_status": status_label,
        "overdue_days": overdue_days,
        "purge_eligible": purge_eligible,
        "created_at": r.created_at.isoformat() if r.created_at else None,
        "active_bindings": bindings,
        "bound_parcel_count": bound_parcel_count,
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
    _ensure_scene_user_role_column(db)
    rows = (
        db.query(InRealmSceneAllowedAvatar)
        .order_by(InRealmSceneAllowedAvatar.avatar_name.asc())
        .all()
    )
    gw_rows = (
        db.query(GatewayCredential)
        .filter(
            GatewayCredential.owner_id.like("avatar:%"),
            GatewayCredential.revoked.is_(False),
        )
        .all()
    )
    gw_ids_by_avatar: dict[str, set[str]] = {}
    gw_id_by_uuid: dict[str, str] = {}
    for gw in gw_rows:
        owner_key = (gw.owner_id or "").strip().lower()
        if owner_key.startswith("avatar:"):
            gw_id_by_uuid[owner_key] = gw.id
        raw_label = (gw.label or "").strip()
        if raw_label.lower().startswith("avatar:"):
            raw_label = raw_label[len("avatar:"):].strip()
        norm_label = _normalize_avatar_name(raw_label)
        if norm_label:
            gw_ids_by_avatar.setdefault(norm_label, set()).add(gw.id)

    enabled_bindings = (
        db.query(RegionBinding)
        .filter(RegionBinding.enabled.is_(True))
        .order_by(RegionBinding.id.desc())
        .all()
    )
    scene_ids = {b.scene_id for b in enabled_bindings if b.scene_id}
    scene_titles: dict[str, str] = {}
    if scene_ids:
        for s_id, s_title in db.query(Scene.id, Scene.title).filter(Scene.id.in_(scene_ids)).all():
            scene_titles[s_id] = s_title or s_id

    bindings_by_gw: dict[str, list[dict[str, Any]]] = {}
    for b in enabled_bindings:
        item = {
            "binding_id": b.id,
            "scene_id": b.scene_id,
            "scene_title": scene_titles.get(b.scene_id, b.scene_id),
            "region_name": (b.region_name or "").strip(),
            "parcel_id": (b.parcel_id or "").strip(),
            "anchor_x": round(float(b.anchor_x or 0.0), 1),
            "anchor_y": round(float(b.anchor_y or 0.0), 1),
            "anchor_z": round(float(b.fixed_altitude_m if b.fixed_altitude_m is not None else (b.anchor_z or 0.0)), 1),
        }
        bindings_by_gw.setdefault(b.gateway_id, []).append(item)

    users_out = []
    for r in rows:
        gw_ids = set(gw_ids_by_avatar.get(_normalize_avatar_name(r.avatar_name), set()))
        lbl_lower = (r.label or "").strip().lower()
        for owner_key, gid in gw_id_by_uuid.items():
            raw_uuid = owner_key[len("avatar:"):]
            if raw_uuid and raw_uuid in lbl_lower:
                gw_ids.add(gid)
        user_bindings: list[dict[str, Any]] = []
        for gid in gw_ids:
            user_bindings.extend(bindings_by_gw.get(gid, []))
        user_bindings.sort(key=lambda x: x["binding_id"], reverse=True)
        users_out.append(_scene_user_to_dict(r, active_bindings=user_bindings))

    env_raw = os.getenv("INREALM_SCENE_ALLOWED_AVATARS", "")
    env_avatars = sorted({_normalize_avatar_name(item) for item in env_raw.split(",") if _normalize_avatar_name(item)})
    return {
        "owner_id": owner_id,
        "users": users_out,
        "env_users": env_avatars,
    }


@router.post("/owner/scene-users", status_code=201)
def owner_add_scene_user(
    body: SceneAllowedAvatarCreate,
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Add or update an SL avatar name and its L$/week billing settings in the database."""
    _ensure_scene_user_role_column(db)
    norm = _normalize_avatar_name(body.avatar_name)
    if not norm:
        raise HTTPException(status_code=422, detail="Avatar name cannot be empty")
    row = db.query(InRealmSceneAllowedAvatar).filter(InRealmSceneAllowedAvatar.avatar_name == norm).one_or_none()
    if row is None:
        row = InRealmSceneAllowedAvatar(
            avatar_name=norm,
            label=(body.label or "").strip(),
            role=body.role,
            price_linden_per_week_scene=body.price_linden_per_week_scene,
            max_concurrent_scenes=body.max_concurrent_scenes,
            paid_balance_linden=body.paid_balance_linden,
            auto_bill_enabled=body.auto_bill_enabled,
        )
        db.add(row)
    else:
        row.label = (body.label or "").strip()
        row.role = body.role
        row.price_linden_per_week_scene = body.price_linden_per_week_scene
        row.max_concurrent_scenes = body.max_concurrent_scenes
        row.paid_balance_linden = body.paid_balance_linden
        row.auto_bill_enabled = body.auto_bill_enabled
    db.commit()
    db.refresh(row)
    return _scene_user_to_dict(row)


@router.post("/owner/scene-users/{avatar_name}/role")
def owner_set_scene_user_role(
    avatar_name: str,
    body: SceneUserRoleRequest,
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Promote or demote a scene user between 'user' and 'creator'."""
    _ensure_scene_user_role_column(db)
    norm = _normalize_avatar_name(avatar_name)
    row = db.query(InRealmSceneAllowedAvatar).filter(InRealmSceneAllowedAvatar.avatar_name == norm).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Scene user not found")
    row.role = body.role
    db.commit()
    db.refresh(row)
    return _scene_user_to_dict(row)


def _resolve_avatar_owner_keys(db: Session, avatar_name: str) -> set[str]:
    """Find all 'avatar:<uuid>' owner_id keys belonging to a Scene User avatar_name."""
    norm = _normalize_avatar_name(avatar_name)
    owner_keys: set[str] = set()
    if not norm:
        return owner_keys
    gws = (
        db.query(GatewayCredential)
        .filter(GatewayCredential.owner_id.like("avatar:%"))
        .all()
    )
    for gw in gws:
        raw_lbl = (gw.label or "").strip()
        if raw_lbl.lower().startswith("avatar:"):
            raw_lbl = raw_lbl[len("avatar:"):].strip()
        if _normalize_avatar_name(raw_lbl) == norm:
            owner_keys.add(gw.owner_id)
    # Also inspect scenes whose description records 'saved by <avatar_name>'
    for s in db.query(Scene).filter(Scene.owner_id.like("avatar:%")).all():
        desc = (s.description or "").strip()
        marker = "saved by "
        idx = desc.lower().find(marker)
        if idx >= 0 and _normalize_avatar_name(desc[idx + len(marker):]) == norm:
            owner_keys.add(s.owner_id)
    return owner_keys


@router.get("/owner/scene-users/{avatar_name}/assets")
def owner_list_scene_user_assets(
    avatar_name: str,
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """List all uploaded 3D GLB models and saved presets/scenes belonging to one Scene User."""
    from sqlalchemy import text
    from ..models import Asset

    _ensure_asset_library_table(db)
    norm = _normalize_avatar_name(avatar_name)
    owner_keys = _resolve_avatar_owner_keys(db, norm)

    models_out: list[dict[str, Any]] = []
    seen_sha: set[str] = set()
    if owner_keys:
        for ok in sorted(owner_keys):
            lib_rows = db.execute(
                text(
                    "SELECT id, name, filename, sha256, size_bytes, media_type, created_at "
                    "FROM inrealm_asset_library WHERE owner_id = :o ORDER BY created_at DESC"
                ),
                {"o": ok},
            ).fetchall()
            for r in lib_rows:
                seen_sha.add(r[3])
                models_out.append({
                    "id": r[0],
                    "name": r[1],
                    "filename": r[2],
                    "sha256": r[3],
                    "size_bytes": int(r[4]),
                    "media_type": r[5],
                    "created_at": r[6],
                    "source": "library",
                    "deletable": True,
                })

    scenes_out: list[dict[str, Any]] = []
    user_scenes = (
        db.query(Scene)
        .filter(Scene.owner_id.in_(owner_keys))
        .order_by(Scene.updated_at.desc())
        .all()
        if owner_keys
        else []
    )
    scene_ids = [s.id for s in user_scenes]
    for s in user_scenes:
        scenes_out.append({
            "id": s.id,
            "title": s.title,
            "visibility": s.visibility or "private",
            "status": s.status or "published",
            "current_revision": s.current_revision,
            "updated_at": s.updated_at.isoformat() if s.updated_at else None,
        })
    if scene_ids:
        for a in db.query(Asset).filter(Asset.scene_id.in_(scene_ids)).all():
            if a.sha256 in seen_sha:
                continue
            seen_sha.add(a.sha256)
            fname = (a.asset_path or "").rsplit("/", 1)[-1] or a.asset_path
            models_out.append({
                "id": f"scene_asset:{a.scene_id}:{a.asset_path}",
                "name": fname.rsplit(".", 1)[0],
                "filename": fname,
                "sha256": a.sha256,
                "size_bytes": int(a.size_bytes or 0),
                "media_type": a.media_type or "model/gltf-binary",
                "created_at": None,
                "source": "scene",
                "scene_id": a.scene_id,
                "deletable": False,
            })

    return {
        "avatar_name": norm,
        "owner_keys": sorted(owner_keys),
        "models": models_out,
        "scenes": scenes_out,
    }


@router.delete("/owner/scene-users/{avatar_name}/assets/{asset_id}")
def owner_delete_scene_user_asset(
    avatar_name: str,
    asset_id: str,
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Admin deletes a GLB model uploaded by a Scene User."""
    from sqlalchemy import text

    _ensure_asset_library_table(db)
    owner_keys = _resolve_avatar_owner_keys(db, avatar_name)
    deleted = 0
    for ok in owner_keys:
        res = db.execute(
            text("DELETE FROM inrealm_asset_library WHERE id = :id AND owner_id = :o"),
            {"id": asset_id, "o": ok},
        )
        deleted += res.rowcount or 0
    if deleted == 0:
        # Fallback: allow admin to delete by id directly if it belongs to any avatar:* owner
        res = db.execute(
            text("DELETE FROM inrealm_asset_library WHERE id = :id AND owner_id LIKE 'avatar:%'"),
            {"id": asset_id},
        )
        deleted = res.rowcount or 0
    db.commit()
    if deleted == 0:
        raise HTTPException(status_code=404, detail="User model asset not found")
    return {"ok": True, "id": asset_id}


def _dedupe_asset_filename(db: Session, raw_filename: str, display_name: str) -> tuple[str, str]:
    """If a different mesh already uses raw_filename, auto-rename to stem_2.glb, stem_3.glb, ..."""
    from sqlalchemy import text

    rows = db.execute(text("SELECT filename FROM inrealm_asset_library")).fetchall()
    existing_lower = {(r[0] or "").strip().lower() for r in rows if r and r[0]}
    if raw_filename.lower() not in existing_lower:
        return raw_filename, display_name
    stem = raw_filename[:-4] if raw_filename.lower().endswith(".glb") else raw_filename
    base_display = display_name.strip() or stem
    idx = 2
    while True:
        candidate = f"{stem}_{idx}.glb"
        if candidate.lower() not in existing_lower:
            new_display = f"{base_display}_{idx}" if base_display.lower() == stem.lower() else f"{base_display} ({idx})"
            return candidate, new_display
        idx += 1


@router.get("/assets/check-hash")
def avatar_check_glb_hash(
    sha256: str = "",
    filename: str = "",
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Check if a GLB with the given SHA256 already exists in cloud storage (instant dedup)."""
    from sqlalchemy import text

    _require_scene_rez_avatar(db, identity)
    _ensure_asset_library_table(db)
    clean_sha = (sha256 or "").strip().lower()
    if len(clean_sha) != 64:
        return {"exists": False}
    row = db.execute(
        text(
            "SELECT id, name, filename, size_bytes FROM inrealm_asset_library "
            "WHERE sha256 = :sha ORDER BY created_at ASC LIMIT 1"
        ),
        {"sha": clean_sha},
    ).fetchone()
    if row is not None and storage.exists(clean_sha):
        fn = row[2] or (filename or "model.glb")
        return {
            "exists": True,
            "id": row[0],
            "name": row[1] or fn.rsplit(".", 1)[0],
            "filename": fn,
            "asset_path": f"assets/models/{fn}",
            "sha256": clean_sha,
            "size_bytes": int(row[3] or 0),
        }
    return {"exists": False}


@router.post("/assets/upload-raw", status_code=status.HTTP_201_CREATED)
async def avatar_upload_glb_asset_raw(
    request: Request,
    filename: str = "model.glb",
    name: str = "",
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Raw binary .glb upload for SL Viewer HTTP client (dedup by SHA256, auto-rename filename collisions)."""
    from sqlalchemy import text

    _require_scene_rez_avatar(db, identity)
    _ensure_asset_library_table(db)
    raw_filename = (filename or "model.glb").strip().replace("\\", "/").rsplit("/", 1)[-1]
    if not raw_filename.lower().endswith(".glb"):
        raw_filename += ".glb"
    data = await request.body()
    if not data:
        raise HTTPException(status_code=422, detail="Empty GLB body")
    digest = storage.sha256_bytes(data)
    if not storage.exists(digest):
        storage.put_bytes(data)
    display_name = name.strip() or raw_filename.rsplit(".", 1)[0]
    asset_id = new_opaque_id("uasset_")
    owner_key = f"avatar:{identity.avatar_uuid}"
    now_iso = datetime.now(timezone.utc).isoformat()
    existing = db.execute(
        text(
            "SELECT id, name, filename FROM inrealm_asset_library "
            "WHERE sha256 = :sha ORDER BY created_at ASC LIMIT 1"
        ),
        {"sha": digest},
    ).fetchone()
    if existing is not None:
        asset_id = existing[0]
        display_name = existing[1] or display_name
        raw_filename = existing[2] or raw_filename
    else:
        raw_filename, display_name = _dedupe_asset_filename(db, raw_filename, display_name)
        db.execute(
            text(
                "INSERT INTO inrealm_asset_library (id, owner_id, name, filename, sha256, size_bytes, media_type, created_at) "
                "VALUES (:id, :o, :n, :fn, :sha, :sz, 'model/gltf-binary', :ts)"
            ),
            {
                "id": asset_id,
                "o": owner_key,
                "n": display_name,
                "fn": raw_filename,
                "sha": digest,
                "sz": len(data),
                "ts": now_iso,
            },
        )
        db.commit()
    return {
        "id": asset_id,
        "name": display_name,
        "filename": raw_filename,
        "asset_path": f"assets/models/{raw_filename}",
        "sha256": digest,
        "size_bytes": len(data),
        "media_type": "model/gltf-binary",
        "deduplicated": existing is not None,
        "created_at": now_iso,
    }


@router.post("/assets/upload", status_code=status.HTTP_201_CREATED)
async def avatar_upload_glb_asset(
    file: UploadFile = File(...),
    name: str = Form(default=""),
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Allow an authorized SL Scene User (User or Creator) to upload a local .glb model to cloud storage."""
    from sqlalchemy import text

    _require_scene_rez_avatar(db, identity)
    _ensure_asset_library_table(db)
    raw_filename = (file.filename or "model.glb").strip()
    if not raw_filename.lower().endswith(".glb"):
        raise HTTPException(status_code=422, detail="Only .glb files are supported")
    data = await file.read()
    if not data:
        raise HTTPException(status_code=422, detail="Empty GLB file")
    digest = storage.sha256_bytes(data)
    if not storage.exists(digest):
        storage.put_bytes(data)
    display_name = name.strip() or raw_filename.rsplit(".", 1)[0]
    asset_id = new_opaque_id("uasset_")
    owner_key = f"avatar:{identity.avatar_uuid}"
    now_iso = datetime.now(timezone.utc).isoformat()
    db.execute(
        text(
            "INSERT INTO inrealm_asset_library (id, owner_id, name, filename, sha256, size_bytes, media_type, created_at) "
            "VALUES (:id, :o, :n, :fn, :sha, :sz, 'model/gltf-binary', :ts)"
        ),
        {
            "id": asset_id,
            "o": owner_key,
            "n": display_name,
            "fn": raw_filename,
            "sha": digest,
            "sz": len(data),
            "ts": now_iso,
        },
    )
    db.commit()
    return {
        "id": asset_id,
        "name": display_name,
        "filename": raw_filename,
        "asset_path": f"assets/models/{raw_filename}",
        "sha256": digest,
        "size_bytes": len(data),
        "media_type": "model/gltf-binary",
        "created_at": now_iso,
    }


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


@router.get("/viewer-key/auto-sync")
def auto_sync_viewer_key(
    identity: SLIdentity = Depends(require_sl_avatar_or_unsigned),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Auto-recover Viewer Key for already-paid/allowed avatars; strictly 403 for unpaid avatars."""
    if not _avatar_is_paid(db, identity):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Avatar is not paid/authorized")
    viewer_key = os.getenv("INREALM_VIEWER_SECRET", "").strip()
    return {
        "ok": True,
        "avatar_uuid": identity.avatar_uuid,
        "avatar_name": identity.username,
        "viewer_key": viewer_key,
    }


@router.get("/trial/status")
def get_trial_status(
    identity: SLIdentity = Depends(require_sl_avatar_or_unsigned),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Return paid/trial status and trigger auto-derez if a 15-min unpaid trial expired."""
    paid = _avatar_is_paid(db, identity)
    if paid:
        return {"paid": True, "trial": {"active": False, "in_cooldown": False, "remaining_sec": 0, "warn_1min": False}}
    trial = _check_or_start_trial(db, identity, start_if_ready=False)
    return {"paid": False, "trial": trial}


# ---------------------------------------------------------------------------
# Private Scene (Poly Haven Plant Pack) — 1 Avatar = 1 Parcel, visible to ALL
# ---------------------------------------------------------------------------
def _ensure_private_plant_scenes_table(db: Session) -> None:
    db.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS inrealm_private_plant_scenes (
                avatar_uuid VARCHAR(64) PRIMARY KEY,
                avatar_name VARCHAR(128) NOT NULL DEFAULT '',
                region_name VARCHAR(128) NOT NULL,
                parcel_local_id INTEGER NOT NULL,
                anchor_json TEXT NOT NULL DEFAULT '[0,0,0]',
                seed INTEGER NOT NULL DEFAULT 1,
                density VARCHAR(16) NOT NULL DEFAULT 'medium',
                foundation_planting BOOLEAN NOT NULL DEFAULT TRUE,
                counts_json TEXT NOT NULL DEFAULT '{}',
                instances_json TEXT NOT NULL DEFAULT '[]',
                updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
            )
            """
        )
    )
    db.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_inrealm_private_plant_parcel "
            "ON inrealm_private_plant_scenes (region_name, parcel_local_id)"
        )
    )
    db.commit()


class PrivatePlantSceneRezRequest(BaseModel):
    region_name: str
    parcel_local_id: int
    anchor: list[float] = Field(default_factory=lambda: [0.0, 0.0, 0.0])
    seed: int = 1
    density: str = "medium"
    foundation_planting: bool = True
    counts: dict[str, int] = Field(default_factory=dict)
    instances: list[dict[str, Any]] = Field(default_factory=list)
    confirm_change_parcel: bool = False


@router.get("/private-scene/mine")
def get_my_private_plant_scene(
    identity: SLIdentity = Depends(require_sl_avatar_or_unsigned),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    _ensure_private_plant_scenes_table(db)
    row = db.execute(
        text(
            "SELECT region_name, parcel_local_id, anchor_json, seed, density, "
            "foundation_planting, counts_json, instances_json, updated_at "
            "FROM inrealm_private_plant_scenes WHERE avatar_uuid = :u"
        ),
        {"u": identity.avatar_uuid},
    ).fetchone()
    if not row:
        return {"bound": False}
    return {
        "bound": True,
        "avatar_uuid": identity.avatar_uuid,
        "region_name": row[0],
        "parcel_local_id": int(row[1]),
        "anchor": json.loads(row[2] or "[0,0,0]"),
        "seed": int(row[3] or 1),
        "density": row[4] or "medium",
        "foundation_planting": bool(row[5]),
        "counts": json.loads(row[6] or "{}"),
        "instances": json.loads(row[7] or "[]"),
        "updated_at": row[8].isoformat() if row[8] else None,
    }


@router.post("/private-scene/rez")
def rez_my_private_plant_scene(
    payload: PrivatePlantSceneRezRequest,
    identity: SLIdentity = Depends(require_sl_avatar_or_unsigned),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Each avatar can rez a Private Plant Pack Scene on at most 1 parcel (supports Change Parcel)."""
    _ensure_private_plant_scenes_table(db)
    reg = (payload.region_name or "").strip()
    pid = int(payload.parcel_local_id)
    if not reg or pid <= 0:
        raise HTTPException(status_code=400, detail="Invalid region_name or parcel_local_id")
    if len(payload.instances) > 60:
        raise HTTPException(status_code=400, detail="Private Scene 上限 60 件物品（乔木 ≤ 20 棵）")
    tree_count = 0
    for inst in payload.instances:
        pid_str = str((inst or {}).get("plant_id") or "").lower()
        name_str = str((inst or {}).get("name") or "").lower()
        layer_str = str((inst or {}).get("layer") or "").lower()
        if layer_str == "tree" or any(k in pid_str for k in ("tree", "pine_", "fir_", "palm", "oak", "birch", "maple")) or "乔木" in name_str:
            if "sapling" not in pid_str or "pine_sapling_medium" in pid_str:
                tree_count += 1
    if tree_count > 20:
        raise HTTPException(status_code=400, detail=f"Private Scene 乔木上限 20 棵（当前 {tree_count} 棵）")

    existing = db.execute(
        text("SELECT region_name, parcel_local_id FROM inrealm_private_plant_scenes WHERE avatar_uuid = :u"),
        {"u": identity.avatar_uuid},
    ).fetchone()
    if existing:
        old_reg, old_pid = str(existing[0]), int(existing[1])
        if (old_reg != reg or old_pid != pid) and not payload.confirm_change_parcel:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "PRIVATE_PARCEL_ALREADY_BOUND",
                    "bound_region": old_reg,
                    "bound_parcel_id": old_pid,
                    "message": f"Your Private Scene is already bound to {old_reg} #{old_pid}. Click Change Parcel to move it here.",
                },
            )

    now = datetime.now(timezone.utc)
    db.execute(
        text(
            """
            INSERT INTO inrealm_private_plant_scenes
                (avatar_uuid, avatar_name, region_name, parcel_local_id, anchor_json,
                 seed, density, foundation_planting, counts_json, instances_json, updated_at)
            VALUES
                (:u, :uname, :reg, :pid, :anchor, :seed, :dens, :found, :counts, :insts, :now)
            ON CONFLICT (avatar_uuid) DO UPDATE SET
                avatar_name = EXCLUDED.avatar_name,
                region_name = EXCLUDED.region_name,
                parcel_local_id = EXCLUDED.parcel_local_id,
                anchor_json = EXCLUDED.anchor_json,
                seed = EXCLUDED.seed,
                density = EXCLUDED.density,
                foundation_planting = EXCLUDED.foundation_planting,
                counts_json = EXCLUDED.counts_json,
                instances_json = EXCLUDED.instances_json,
                updated_at = EXCLUDED.updated_at
            """
        ),
        {
            "u": identity.avatar_uuid,
            "uname": identity.username or "",
            "reg": reg,
            "pid": pid,
            "anchor": json.dumps(payload.anchor[:3]),
            "seed": int(payload.seed),
            "dens": (payload.density or "medium")[:16],
            "found": bool(payload.foundation_planting),
            "counts": json.dumps(payload.counts),
            "insts": json.dumps(payload.instances),
            "now": now,
        },
    )
    db.commit()
    return {
        "ok": True,
        "region_name": reg,
        "parcel_local_id": pid,
        "instance_count": len(payload.instances),
    }


@router.delete("/private-scene/mine")
def clear_my_private_plant_scene(
    identity: SLIdentity = Depends(require_sl_avatar_or_unsigned),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    _ensure_private_plant_scenes_table(db)
    db.execute(
        text("DELETE FROM inrealm_private_plant_scenes WHERE avatar_uuid = :u"),
        {"u": identity.avatar_uuid},
    )
    db.commit()
    return {"ok": True}


@router.get("/private-scene/parcel")
def get_parcel_private_plant_scenes(
    region_name: str,
    parcel_local_id: int,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Publicly readable by ALL visitors entering this parcel (no paywall, no viewer limit)."""
    _ensure_private_plant_scenes_table(db)
    rows = db.execute(
        text(
            "SELECT avatar_uuid, avatar_name, anchor_json, seed, instances_json, updated_at "
            "FROM inrealm_private_plant_scenes "
            "WHERE region_name = :reg AND parcel_local_id = :pid "
            "ORDER BY updated_at DESC"
        ),
        {"reg": (region_name or "").strip(), "pid": int(parcel_local_id)},
    ).fetchall()
    scenes = []
    for r in rows:
        try:
            insts = json.loads(r[4] or "[]")
        except Exception:
            insts = []
        if not insts:
            continue
        scenes.append(
            {
                "avatar_uuid": r[0],
                "avatar_name": r[1] or "",
                "anchor": json.loads(r[2] or "[0,0,0]"),
                "seed": int(r[3] or 1),
                "instances": insts,
                "updated_at": r[5].isoformat() if r[5] else None,
            }
        )
    return {
        "region_name": (region_name or "").strip(),
        "parcel_local_id": int(parcel_local_id),
        "scenes": scenes,
    }


BASIC_SCENE_WEEKLY_LINDEN = 25
FULL_SCENE_WEEKLY_LINDEN = 65
ALTITUDE_FINE_TUNE_MAX_M = 15.0
CROSS_TENANT_PROTECT_M = 80.0
REZ_MAX_DIST_FROM_AVATAR_M = 30.0


def _ensure_parcel_license_table(db: Session) -> None:
    from sqlalchemy import text
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS inrealm_parcel_licenses (
            id VARCHAR(64) PRIMARY KEY,
            avatar_uuid VARCHAR(64) NOT NULL,
            avatar_name VARCHAR(128) NOT NULL DEFAULT '',
            gateway_id VARCHAR(128) NOT NULL,
            region_name VARCHAR(128) NOT NULL,
            parcel_id VARCHAR(128) NOT NULL,
            base_anchor_z DOUBLE PRECISION,
            plan_tier VARCHAR(16) NOT NULL DEFAULT 'full',
            status VARCHAR(16) NOT NULL DEFAULT 'active',
            expires_at TIMESTAMP WITH TIME ZONE,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL,
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL
        )
    """))


def _norm_slot(region_name: str, parcel_id: str) -> tuple[str, str]:
    return (region_name or "").strip().lower(), (parcel_id or "").strip().lower()


def _find_matching_parcel_license(
    db: Session,
    avatar_uuid: str,
    region_name: str,
    parcel_id: str,
    anchor_z: float,
) -> dict[str, Any] | None:
    from sqlalchemy import text
    _ensure_parcel_license_table(db)
    r_norm, p_norm = _norm_slot(region_name, parcel_id)
    rows = db.execute(
        text("""
            SELECT id, avatar_uuid, avatar_name, gateway_id, region_name, parcel_id,
                   base_anchor_z, plan_tier, status, expires_at
            FROM inrealm_parcel_licenses
            WHERE avatar_uuid = :u AND region_name = :r AND parcel_id = :p AND status = 'active'
            ORDER BY updated_at DESC
        """),
        {"u": avatar_uuid, "r": r_norm, "p": p_norm},
    ).fetchall()
    now = datetime.now(timezone.utc)
    best_match = None
    best_dist = 1e9
    for row in rows:
        exp = row[9]
        if exp is not None:
            exp_utc = exp if exp.tzinfo is not None else exp.replace(tzinfo=timezone.utc)
            if exp_utc < now:
                continue
        bz = row[6]
        if bz is None:
            if best_match is None:
                best_match = row
            continue
        dist = abs(float(anchor_z) - float(bz))
        if dist <= ALTITUDE_FINE_TUNE_MAX_M and dist < best_dist:
            best_dist = dist
            best_match = row
    if best_match is None:
        return None
    return {
        "id": best_match[0],
        "avatar_uuid": best_match[1],
        "avatar_name": best_match[2],
        "gateway_id": best_match[3],
        "region_name": best_match[4],
        "parcel_id": best_match[5],
        "base_anchor_z": float(best_match[6]) if best_match[6] is not None else None,
        "plan_tier": "basic" if str(best_match[7] or "").lower() == "basic" else "full",
        "status": best_match[8],
        "expires_at": best_match[9].isoformat() if best_match[9] is not None else None,
    }


def _check_80m_protection_conflict(
    db: Session,
    avatar_uuid: str,
    region_name: str,
    parcel_id: str,
    target_z: float,
    exclude_license_id: str | None = None,
) -> dict[str, Any] | None:
    """Return privacy-safe conflict info if another user has an active license within 80m."""
    from sqlalchemy import text
    _ensure_parcel_license_table(db)
    r_norm, p_norm = _norm_slot(region_name, parcel_id)
    rows = db.execute(
        text("""
            SELECT id, avatar_uuid, base_anchor_z, expires_at
            FROM inrealm_parcel_licenses
            WHERE region_name = :r AND parcel_id = :p AND status = 'active'
              AND base_anchor_z IS NOT NULL AND avatar_uuid <> :u
        """),
        {"r": r_norm, "p": p_norm, "u": avatar_uuid},
    ).fetchall()
    now = datetime.now(timezone.utc)
    for row in rows:
        if exclude_license_id and row[0] == exclude_license_id:
            continue
        exp = row[3]
        if exp is not None:
            exp_utc = exp if exp.tzinfo is not None else exp.replace(tzinfo=timezone.utc)
            if exp_utc < now:
                continue
        other_z = float(row[2])
        if abs(float(target_z) - other_z) < CROSS_TENANT_PROTECT_M:
            suggested_up = round(other_z + CROSS_TENANT_PROTECT_M, 1)
            suggested_down = round(max(0.0, other_z - CROSS_TENANT_PROTECT_M), 1)
            return {
                "conflict": True,
                "protect_radius_m": CROSS_TENANT_PROTECT_M,
                "suggested_up_z": suggested_up,
                "suggested_down_z": suggested_down if other_z >= CROSS_TENANT_PROTECT_M else None,
                "message": (
                    f"当前高度（Z≈{target_z:.1f}m）处于其他租户的 {CROSS_TENANT_PROTECT_M:.0f}m 保护范围内，"
                    f"无法开通或改绑至此高度。建议移动到 Z ≥ {suggested_up:.1f}m"
                    + (f"（或 Z ≤ {suggested_down:.1f}m）" if other_z >= CROSS_TENANT_PROTECT_M else "")
                    + " 后重试。"
                ),
            }
    return None


def _upsert_parcel_license(
    db: Session,
    *,
    license_id: str | None = None,
    avatar_uuid: str,
    avatar_name: str,
    gateway_id: str,
    region_name: str,
    parcel_id: str,
    base_anchor_z: float | None,
    plan_tier: str,
) -> str:
    from sqlalchemy import text
    import uuid as _uuid
    _ensure_parcel_license_table(db)
    r_norm, p_norm = _norm_slot(region_name, parcel_id)
    now = datetime.now(timezone.utc)
    lic_id = license_id or f"lic_{_uuid.uuid4().hex[:16]}"
    tier = "basic" if str(plan_tier).strip().lower() == "basic" else "full"
    db.execute(
        text("""
            INSERT INTO inrealm_parcel_licenses (
                id, avatar_uuid, avatar_name, gateway_id, region_name, parcel_id,
                base_anchor_z, plan_tier, status, expires_at, created_at, updated_at
            )
            VALUES (:id, :u, :n, :g, :r, :p, :z, :t, 'active', NULL, :now, :now)
            ON CONFLICT (id) DO UPDATE SET
                region_name = EXCLUDED.region_name,
                parcel_id = EXCLUDED.parcel_id,
                base_anchor_z = EXCLUDED.base_anchor_z,
                plan_tier = EXCLUDED.plan_tier,
                status = 'active',
                updated_at = EXCLUDED.updated_at
        """),
        {"id": lic_id, "u": avatar_uuid, "n": avatar_name, "g": gateway_id, "r": r_norm, "p": p_norm, "z": base_anchor_z, "t": tier, "now": now},
    )
    return lic_id


def _derezz_license_bindings(db: Session, gateway_id: str, region_name: str, parcel_id: str, base_anchor_z: float | None) -> int:
    r_norm, p_norm = _norm_slot(region_name, parcel_id)
    bindings = (
        db.query(RegionBinding)
        .filter(RegionBinding.gateway_id == gateway_id, RegionBinding.enabled.is_(True))
        .all()
    )
    count = 0
    for b in bindings:
        br, bp = _norm_slot(b.region_name or "", b.parcel_id or "")
        if br != r_norm or bp != p_norm:
            continue
        bz = float(b.fixed_altitude_m if b.fixed_altitude_m is not None else (b.anchor_z or 0.0))
        if base_anchor_z is None or abs(bz - base_anchor_z) <= ALTITUDE_FINE_TUNE_MAX_M:
            b.enabled = False
            count += 1
    return count


class ParcelLicenseTierSwitchRequest(BaseModel):
    license_id: str | None = None
    region_name: str | None = None
    parcel_id: str | None = None
    anchor_z: float | None = None
    plan_tier: str = Field(pattern="^(basic|full)$")


class ParcelLicenseRebindRequest(BaseModel):
    license_id: str
    target_region_name: str = Field(min_length=1, max_length=128)
    target_parcel_id: str = Field(min_length=1, max_length=128)
    target_anchor_z: float = Field(ge=0.0, le=4096.0)


@router.get("/parcel-license/check")
def check_parcel_license(
    region_name: str,
    parcel_id: str,
    anchor_z: float,
    identity: SLIdentity = Depends(require_sl_avatar_or_unsigned),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Pre-check whether current (region, parcel, anchor_z) matches an owned license or hits another tenant's 80m protection zone."""
    matched = _find_matching_parcel_license(db, identity.avatar_uuid, region_name, parcel_id, anchor_z)
    if matched is not None:
        return {
            "ok": True,
            "licensed": True,
            "license": matched,
            "conflict": None,
            "fine_tune_max_m": ALTITUDE_FINE_TUNE_MAX_M,
            "protect_radius_m": CROSS_TENANT_PROTECT_M,
        }
    conflict = _check_80m_protection_conflict(db, identity.avatar_uuid, region_name, parcel_id, anchor_z)
    return {
        "ok": True,
        "licensed": False,
        "license": None,
        "conflict": conflict,
        "fine_tune_max_m": ALTITUDE_FINE_TUNE_MAX_M,
        "protect_radius_m": CROSS_TENANT_PROTECT_M,
    }


@router.get("/parcel-license/list")
def list_parcel_licenses(
    identity: SLIdentity = Depends(require_sl_avatar_or_unsigned),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from sqlalchemy import text
    _ensure_parcel_license_table(db)
    rows = db.execute(
        text("""
            SELECT id, region_name, parcel_id, base_anchor_z, plan_tier, status, expires_at, updated_at
            FROM inrealm_parcel_licenses
            WHERE avatar_uuid = :u AND status = 'active'
            ORDER BY updated_at DESC
        """),
        {"u": identity.avatar_uuid},
    ).fetchall()
    licenses = [
        {
            "id": r[0],
            "region_name": r[1],
            "parcel_id": r[2],
            "base_anchor_z": float(r[3]) if r[3] is not None else None,
            "plan_tier": "basic" if str(r[4] or "").lower() == "basic" else "full",
            "weekly_price_linden": BASIC_SCENE_WEEKLY_LINDEN if str(r[4] or "").lower() == "basic" else FULL_SCENE_WEEKLY_LINDEN,
            "status": r[5],
            "expires_at": r[6].isoformat() if r[6] is not None else None,
        }
        for r in rows
    ]
    return {"ok": True, "licenses": licenses}


@router.post("/parcel-license/plan-tier")
def switch_parcel_license_tier(
    body: ParcelLicenseTierSwitchRequest,
    identity: SLIdentity = Depends(require_sl_avatar_or_unsigned),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Switch a single Parcel License between Full (L$65/wk) and Basic (L$25/wk).

    Downgrading Full -> Basic IMMEDIATELY derezzes ONLY active scenes in THAT
    Parcel License's ±30m altitude slot and locks out Full for that license.
    """
    from sqlalchemy import text
    _ensure_parcel_license_table(db)
    target_tier = body.plan_tier.strip().lower()
    lic: dict[str, Any] | None = None
    row = None
    if body.license_id:
        row = db.execute(
            text("""
                SELECT id, avatar_uuid, avatar_name, gateway_id, region_name, parcel_id, base_anchor_z, plan_tier, status, expires_at
                FROM inrealm_parcel_licenses WHERE id = :id AND avatar_uuid = :u AND status = 'active'
            """),
            {"id": body.license_id, "u": identity.avatar_uuid},
        ).fetchone()
        if row is not None:
            lic = {
                "id": row[0], "avatar_uuid": row[1], "avatar_name": row[2], "gateway_id": row[3],
                "region_name": row[4], "parcel_id": row[5],
                "base_anchor_z": float(row[6]) if row[6] is not None else None,
                "plan_tier": "basic" if str(row[7] or "").lower() == "basic" else "full",
                "expires_at": row[9].isoformat() if row[9] is not None else None,
            }
    elif body.region_name and body.parcel_id and body.anchor_z is not None:
        lic = _find_matching_parcel_license(db, identity.avatar_uuid, body.region_name, body.parcel_id, body.anchor_z)
    if lic is None:
        raise HTTPException(status_code=404, detail="未找到当前高度对应的有效 Parcel License。")

    cur_tier = lic["plan_tier"]
    derezzed_count = 0
    if target_tier == "basic" and cur_tier != "basic":
        derezzed_count = _derezz_license_bindings(db, lic["gateway_id"], lic["region_name"], lic["parcel_id"], lic["base_anchor_z"])
        _upsert_parcel_license(
            db, license_id=lic["id"], avatar_uuid=identity.avatar_uuid, avatar_name=identity.username,
            gateway_id=lic["gateway_id"], region_name=lic["region_name"], parcel_id=lic["parcel_id"],
            base_anchor_z=lic["base_anchor_z"], plan_tier="basic",
        )
        db.commit()
        return {
            "ok": True, "license_id": lic["id"], "plan_tier": "basic",
            "weekly_price_linden": BASIC_SCENE_WEEKLY_LINDEN, "derezzed_count": derezzed_count,
            "charged_linden": 0, "billable_days": 0,
            "message": f"该 Parcel License 已降档至 Basic（L$25/周），已自动卸载本层 {derezzed_count} 个场景并锁定本层 Full 权限。",
        }

    if target_tier == "full" and cur_tier != "full":
        import math as _math
        now_utc = datetime.now(timezone.utc)
        exp_raw = lic.get("expires_at")
        if exp_raw:
            exp_dt = datetime.fromisoformat(exp_raw)
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            rem_sec = max(0.0, (exp_dt - now_utc).total_seconds())
            billable_days = max(1, min(7, int(_math.ceil(rem_sec / 86400.0)))) if rem_sec > 0 else 7
        else:
            billable_days = 7
        weekly_diff = FULL_SCENE_WEEKLY_LINDEN - BASIC_SCENE_WEEKLY_LINDEN
        upgrade_diff = int(_math.ceil(weekly_diff * billable_days / 7.0))
        allowed_row = _get_allowed_avatar_row(db, identity)
        if allowed_row is not None:
            bal = int(allowed_row.paid_balance_linden or 0)
            if bal < upgrade_diff:
                raise HTTPException(
                    status_code=status.HTTP_402_PAYMENT_REQUIRED,
                    detail=f"余额不足（当前 L${bal}，按 {billable_days} 天向上取整补差价需 L${upgrade_diff}），请先充值。",
                )
            allowed_row.paid_balance_linden = bal - upgrade_diff
        _upsert_parcel_license(
            db, license_id=lic["id"], avatar_uuid=identity.avatar_uuid, avatar_name=identity.username,
            gateway_id=lic["gateway_id"], region_name=lic["region_name"], parcel_id=lic["parcel_id"],
            base_anchor_z=lic["base_anchor_z"], plan_tier="full",
        )
        db.commit()
        return {
            "ok": True, "license_id": lic["id"], "plan_tier": "full",
            "weekly_price_linden": FULL_SCENE_WEEKLY_LINDEN, "derezzed_count": 0,
            "charged_linden": upgrade_diff, "billable_days": billable_days,
            "message": f"该 Parcel License 已升级至 Full（按 {billable_days} 天计费，不足 1 天按 1 天算，实扣 L${upgrade_diff}），本层 Full 场景权限已解锁。",
        }

    return {
        "ok": True, "license_id": lic["id"], "plan_tier": cur_tier,
        "weekly_price_linden": BASIC_SCENE_WEEKLY_LINDEN if cur_tier == "basic" else FULL_SCENE_WEEKLY_LINDEN,
        "derezzed_count": 0, "message": f"该 Parcel License 当前已是 {cur_tier.upper()}。",
    }


@router.post("/parcel-license/rebind")
def rebind_parcel_license(
    body: ParcelLicenseRebindRequest,
    identity: SLIdentity = Depends(require_sl_avatar_or_unsigned),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """L$0 rebind an existing active Parcel License to a new (region, parcel, anchor_z).

    Validates the 80m cross-tenant protection zone, derezzes old slot scenes,
    and resets base_anchor_z=None so the new location prompts Confirm Rez once.
    """
    from sqlalchemy import text
    _ensure_parcel_license_table(db)
    row = db.execute(
        text("""
            SELECT id, gateway_id, region_name, parcel_id, base_anchor_z, plan_tier
            FROM inrealm_parcel_licenses WHERE id = :id AND avatar_uuid = :u AND status = 'active'
        """),
        {"id": body.license_id, "u": identity.avatar_uuid},
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="未找到可改绑的有效 Parcel License。")
    conflict = _check_80m_protection_conflict(
        db, identity.avatar_uuid, body.target_region_name, body.target_parcel_id, body.target_anchor_z,
        exclude_license_id=body.license_id,
    )
    if conflict is not None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=conflict["message"])
    derezzed = _derezz_license_bindings(db, row[1], row[2], row[3], float(row[4]) if row[4] is not None else None)
    _upsert_parcel_license(
        db, license_id=row[0], avatar_uuid=identity.avatar_uuid, avatar_name=identity.username,
        gateway_id=row[1], region_name=body.target_region_name, parcel_id=body.target_parcel_id,
        base_anchor_z=None, plan_tier=row[5],
    )
    db.commit()
    return {
        "ok": True,
        "license_id": row[0],
        "plan_tier": row[5],
        "derezzed_count": derezzed,
        "cost_linden": 0,
        "message": "改绑成功（L$0）。原位置场景已卸载，新位置首次应用场景时请确认基准高度。",
    }


class ParcelLicenseRevokeRequest(BaseModel):
    license_id: str


@router.get("/account/summary")
def get_account_summary(
    identity: SLIdentity = Depends(require_sl_avatar_or_unsigned),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Return current avatar L$ balance + all active Parcel Licenses in one call."""
    from sqlalchemy import text
    _ensure_parcel_license_table(db)
    allowed_row = _get_allowed_avatar_row(db, identity)
    balance = int(allowed_row.paid_balance_linden or 0) if allowed_row is not None else 0
    rows = db.execute(
        text("""
            SELECT id, region_name, parcel_id, base_anchor_z, plan_tier, status, expires_at
            FROM inrealm_parcel_licenses
            WHERE avatar_uuid = :u AND status = 'active'
            ORDER BY updated_at DESC
        """),
        {"u": identity.avatar_uuid},
    ).fetchall()
    licenses = [
        {
            "id": r[0],
            "region_name": r[1],
            "parcel_id": r[2],
            "base_anchor_z": float(r[3]) if r[3] is not None else None,
            "plan_tier": "basic" if str(r[4] or "").lower() == "basic" else "full",
            "weekly_price_linden": BASIC_SCENE_WEEKLY_LINDEN if str(r[4] or "").lower() == "basic" else FULL_SCENE_WEEKLY_LINDEN,
            "status": r[5],
            "expires_at": r[6].isoformat() if r[6] is not None else None,
        }
        for r in rows
    ]
    return {
        "ok": True,
        "avatar_uuid": identity.avatar_uuid,
        "avatar_name": identity.username,
        "paid_balance_linden": balance,
        "licenses": licenses,
    }


@router.post("/parcel-license/revoke")
def revoke_parcel_license(
    body: ParcelLicenseRevokeRequest,
    identity: SLIdentity = Depends(require_sl_avatar_or_unsigned),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Delete / revoke a Parcel License, derezzing its active scenes and freeing the 80m protection zone."""
    from sqlalchemy import text
    _ensure_parcel_license_table(db)
    row = db.execute(
        text("""
            SELECT id, gateway_id, region_name, parcel_id, base_anchor_z
            FROM inrealm_parcel_licenses WHERE id = :id AND avatar_uuid = :u AND status = 'active'
        """),
        {"id": body.license_id, "u": identity.avatar_uuid},
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="未找到该有效的 Parcel License。")
    derezzed = _derezz_license_bindings(db, row[1], row[2], row[3], float(row[4]) if row[4] is not None else None)
    now = datetime.now(timezone.utc)
    db.execute(
        text("UPDATE inrealm_parcel_licenses SET status = 'revoked', updated_at = :now WHERE id = :id"),
        {"id": body.license_id, "now": now},
    )
    db.commit()
    return {
        "ok": True,
        "license_id": row[0],
        "derezzed_count": derezzed,
        "message": f"已删除该 Parcel 权限并卸载 {derezzed} 个场景，该高度 80m 保护区已释放。",
    }


def _scene_tier_and_price(scene: Scene, manifest: dict[str, Any] | None = None) -> tuple[str, int]:
    """Return ('basic', 25) for Basic Scenes (water/land/sky only) or ('full', 65) for Full Scenes."""
    m = manifest or {}
    raw_tier = str(m.get("tier") or "").strip().lower()
    sid = str(scene.id or "").strip().lower()
    title = str(scene.title or "").strip().lower()
    if raw_tier == "basic" or sid.startswith("basic_") or title.startswith("basic -") or title.startswith("basic:"):
        return ("basic", BASIC_SCENE_WEEKLY_LINDEN)
    return ("full", FULL_SCENE_WEEKLY_LINDEN)


@router.get("/scenes")
def list_rezzable_scenes(
    include_basic: bool = False,
    identity: SLIdentity = Depends(require_sl_avatar_or_unsigned),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """List scenes this avatar can rez (paid users unlimited; unpaid users can see & try public scenes for 15 min)."""
    paid = _avatar_is_paid(db, identity)
    trial = {"active": False, "in_cooldown": False, "remaining_sec": 0, "warn_1min": False}
    if not paid:
        trial = _check_or_start_trial(db, identity, start_if_ready=False)
    authorized = paid or not trial.get("in_cooldown", False)
    items = []
    # Always list public scenes even for unpaid/unsigned users so they can browse & try for 15 min
    public_scenes = db.query(Scene).filter(Scene.status == "published", Scene.visibility == "public").order_by(Scene.updated_at.desc()).all()
    private_scenes = []
    if authorized and identity.session_id != "sl-unsigned":
        granted_ids = [
            g.scene_id
            for g in db.query(SceneAvatarGrant)
            .filter(SceneAvatarGrant.avatar_uuid == identity.avatar_uuid, SceneAvatarGrant.enabled.is_(True))
            .all()
        ]
        private_scenes = (
            db.query(Scene)
            .filter(
                Scene.id.in_(granted_ids),
                Scene.status == "published",
                Scene.visibility.in_(["private", "unlisted"]),
            )
            .order_by(Scene.updated_at.desc())
            .all()
            if granted_ids
            else []
        )
        # Enforce strict per-avatar ownership for avatar-saved private scenes
        # (so marisafeila never sees fashiona's private scenes and vice versa).
        my_owner_key = f"avatar:{identity.avatar_uuid}"
        private_scenes = [
            s for s in private_scenes
            if not (s.owner_id or "").startswith("avatar:") or s.owner_id == my_owner_key
        ]
    if authorized or public_scenes:
        seen_ids: set[str] = set()
        scenes = []
        for candidate in [*private_scenes, *public_scenes]:
            if candidate.id not in seen_ids:
                seen_ids.add(candidate.id)
                scenes.append(candidate)
        for s in scenes:
            active = (
                db.query(RegionBinding)
                .filter(RegionBinding.scene_id == s.id, RegionBinding.enabled.is_(True))
                .order_by(RegionBinding.id.desc())
                .first()
            )
            rev = (
                db.query(SceneRevision)
                .filter(SceneRevision.scene_id == s.id, SceneRevision.revision_number == s.current_revision)
                .first()
            )
            manifest: dict[str, Any] = {}
            if rev is not None and rev.manifest_json:
                try:
                    parsed = json.loads(rev.manifest_json)
                    if isinstance(parsed, dict):
                        manifest = parsed
                except Exception:
                    manifest = {}
            gt = str(manifest.get("ground_type") or "ocean")
            raw_caps = manifest.get("capabilities") if isinstance(manifest.get("capabilities"), dict) else None
            caps = (
                {
                    "sky": bool(raw_caps.get("sky", True)),
                    "ocean": bool(raw_caps.get("ocean", gt == "ocean")),
                    "river_lake": bool(raw_caps.get("river_lake", False)),
                    "season": bool(raw_caps.get("season", False)),
                    "wind": bool(raw_caps.get("wind", False)),
                    "foliage_scale": bool(raw_caps.get("foliage_scale", False)),
            "weather_rain": bool(raw_caps.get("weather_rain", True)),
            "weather_snow": bool(raw_caps.get("weather_snow", True)),
                    "weather_rain": bool(raw_caps.get("weather_rain", True)),
                    "weather_snow": bool(raw_caps.get("weather_snow", True)),
                }
                if raw_caps is not None
                else {
                    "sky": True,
                    "ocean": bool(manifest.get("ocean_enabled", gt != "land_only")),
                    "river_lake": bool(manifest.get("water")),
                    "season": False,
                    "wind": False,
                    "foliage_scale": False,
        "weather_rain": True,
        "weather_snow": True,
            "weather_rain": True,
            "weather_snow": True,
                    "weather_rain": True,
                    "weather_snow": True,
                }
            )
            tier, weekly_price = _scene_tier_and_price(s, manifest)
            if not include_basic and tier == "basic":
                continue
            items.append({
                "scene_id": s.id,
                "title": s.title,
                "description": s.description,
                "visibility": s.visibility or "public",
                "status": s.status or "published",
                "tier": tier,
                "weekly_price": weekly_price,
                "current_revision": s.current_revision,
                "capabilities": caps,
                "active_binding": _binding_summary(active) if active else None,
            })
    role = _avatar_role(db, identity)
    return {
        "avatar_uuid": identity.avatar_uuid,
        "avatar_name": identity.username,
        "role": role,
        "is_creator": role == "creator",
        "authorized": authorized,
        "paid": paid,
        "trial": trial,
        "scenes": items,
    }


@router.post("/scenes/{scene_id}/rez")
def rez_scene_for_avatar(
    scene_id: str,
    body: RezSceneRequest,
    identity: SLIdentity = Depends(require_sl_avatar_or_unsigned),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Rez a scene at a new region/parcel using avatar identity only, auto-unbinding any previous parcel."""
    paid = _avatar_is_paid(db, identity)
    trial: dict[str, Any] | None = None
    if not paid:
        trial = _check_or_start_trial(db, identity, start_if_ready=True)
        if not trial.get("active"):
            wait_min = max(1, (int(trial.get("cooldown_remaining_sec", 0)) + 59) // 60)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Free 15-minute trial ended. Try again in {wait_min} min, or click 'Pay for InRealm Scene' to keep using scenes now.",
            )
    scene = db.query(Scene).filter(Scene.id == scene_id, Scene.status == "published").one_or_none()
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found or not published")
    if scene.visibility in {"private", "unlisted"}:
        if identity.session_id == "sl-unsigned":
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Viewer Key required for non-public scenes",
            )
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
        has_acl = (
            db.query(InRealmParcelAccess)
            .filter(InRealmParcelAccess.parcel_uuid == target_parcel, InRealmParcelAccess.enabled.is_(True))
            .one_or_none()
        )
        if has_acl is not None:
            _require_parcel_build_access(db, target_parcel, identity)

    gw_id = _avatar_gateway_id(db, identity)

    # Enforce strict billing & per-user parcel quota (no grace period for negative balance).
    # - Negative balance -> block Rez immediately and prompt Pay for InRealm Scene.
    # - Switching scenes on an ALREADY active parcel -> free (no extra slot).
    # - Rezzing on a NEW parcel beyond max_concurrent_scenes -> require explicit confirmation (65 L$/week).
    allowed_row = _get_allowed_avatar_row(db, identity)
    if allowed_row is not None and int(allowed_row.paid_balance_linden or 0) < 0:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail=(
                f"账户已欠费（余额 L${int(allowed_row.paid_balance_linden or 0)}），已暂停 Rez 权限（无宽限期）。"
                "请先点击「Pay for InRealm Scene」充值；欠费满 1 个月后个人预设与模型将被清理。"
            ),
        )
    max_parcels = max(1, int(allowed_row.max_concurrent_scenes or 1)) if allowed_row is not None else 1
    active_manifest_for_tier: dict[str, Any] = {}
    if scene.current_revision >= 1:
        _t_rev = (
            db.query(SceneRevision)
            .filter(SceneRevision.scene_id == scene.id, SceneRevision.revision_number == scene.current_revision)
            .one_or_none()
        )
        if _t_rev is not None and _t_rev.manifest_json:
            try:
                _parsed = json.loads(_t_rev.manifest_json)
                if isinstance(_parsed, dict):
                    active_manifest_for_tier = _parsed
            except Exception:
                pass
    scene_tier, tier_default_price = _scene_tier_and_price(scene, active_manifest_for_tier)
    req_z = float(body.fixed_altitude_m if body.fixed_altitude_m is not None else (body.anchor_z or 0.0))
    if body.avatar_z is not None and abs(req_z - float(body.avatar_z)) > REZ_MAX_DIST_FROM_AVATAR_M:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"禁止在当前角色高度 ±{REZ_MAX_DIST_FROM_AVATAR_M:.0f}m 以外 Rez 场景"
                f"（当前角色 Z={float(body.avatar_z):.1f}m，目标 Z={req_z:.1f}m）。请先移动到目标高度附近再操作。"
            ),
        )
    matched_lic = _find_matching_parcel_license(db, identity.avatar_uuid, target_region, target_parcel, req_z)
    if matched_lic is None:
        conflict = _check_80m_protection_conflict(db, identity.avatar_uuid, target_region, target_parcel, req_z)
        if conflict is not None:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=conflict["message"])
    if matched_lic is not None and matched_lic["plan_tier"] == "basic" and scene_tier == "full":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="当前高度 Parcel License 为 Basic（L$25/周），已锁定本层 Full 场景权限。请升级本层至 Full（L$65/周）后再使用。",
        )
    if scene_tier == "basic":
        weekly_cost = BASIC_SCENE_WEEKLY_LINDEN
    else:
        weekly_cost = int(allowed_row.price_linden_per_week_scene or FULL_SCENE_WEEKLY_LINDEN) if allowed_row is not None else FULL_SCENE_WEEKLY_LINDEN
    from sqlalchemy import text as _sqlt
    _ensure_parcel_license_table(db)
    existing_lic_count = int(db.execute(
        _sqlt("SELECT COUNT(*) FROM inrealm_parcel_licenses WHERE avatar_uuid = :u AND status = 'active'"),
        {"u": identity.avatar_uuid},
    ).scalar() or 0)
    if paid and matched_lic is None and existing_lic_count >= 1:
        if not body.confirm_extra_slot:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"EXTRA_PARCEL_FEE_REQUIRED: 每个高度/地块的 Parcel License 需要单独计费，费用为 {weekly_cost} L$/week，请确认。"
                    "（选择「改绑已有授权」免费迁移原授权，或选择「新增 Parcel License」付费开通）"
                ),
            )
        if allowed_row is not None:
            bal = int(allowed_row.paid_balance_linden or 0)
            if bal < weekly_cost:
                raise HTTPException(
                    status_code=status.HTTP_402_PAYMENT_REQUIRED,
                    detail=f"余额不足（当前 L${bal}，新增 Parcel License 需 L${weekly_cost}/week），请先充值。",
                )
            allowed_row.max_concurrent_scenes = existing_lic_count + 1
            allowed_row.paid_balance_linden = bal - weekly_cost
            db.flush()

    # Determine whether the request carries an explicit placement override or defaults.
    is_default_zero_placement = (
        body.placement_mode == "parcel_center"
        and abs(body.anchor_x) < 1e-6
        and abs(body.anchor_y) < 1e-6
        and abs(body.anchor_z) < 1e-6
        and abs(body.rotation_yaw_deg) < 1e-6
        and body.fixed_altitude_m is None
    )
    is_viewer_default_rez = (
        body.placement_mode == "parcel_center"
        and abs(body.rotation_yaw_deg) < 1e-6
    )

    saved_ax = body.anchor_x
    saved_ay = body.anchor_y
    saved_az = body.anchor_z
    saved_yaw = body.rotation_yaw_deg
    saved_mode = body.placement_mode
    saved_elev = body.elevation_mode
    saved_fixed_alt = body.fixed_altitude_m

    req_z = float(body.fixed_altitude_m if body.fixed_altitude_m is not None else (body.anchor_z or 0.0))
    if body.avatar_z is not None and abs(req_z - float(body.avatar_z)) > REZ_MAX_DIST_FROM_AVATAR_M:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"禁止在当前角色高度 ±{REZ_MAX_DIST_FROM_AVATAR_M:.0f}m 以外 Rez 场景"
                f"（当前角色 Z={float(body.avatar_z):.1f}m，目标 Z={req_z:.1f}m）。请先移动到目标高度附近再操作。"
            ),
        )

    if (is_default_zero_placement or is_viewer_default_rez) and scene.current_revision >= 1:
        rev = (
            db.query(SceneRevision)
            .filter(SceneRevision.scene_id == scene.id, SceneRevision.revision_number == scene.current_revision)
            .one_or_none()
        )
        if rev is not None and rev.manifest_json:
            try:
                m = json.loads(rev.manifest_json)
                pl = m.get("placement") if isinstance(m, dict) else None
                if isinstance(pl, dict):
                    px = float(pl.get("anchor_x", 0.0) or 0.0)
                    py = float(pl.get("anchor_y", 0.0) or 0.0)
                    pz = float(pl.get("anchor_z", 0.0) or 0.0)
                    pyaw = float(pl.get("rotation_yaw_deg", 0.0) or 0.0)
                    same_floor_as_saved = is_default_zero_placement or (abs(req_z - pz) < 60.0)
                    if any(abs(v) > 1e-6 for v in (px, py, pz, pyaw)) and same_floor_as_saved:
                        saved_ax, saved_ay, saved_az, saved_yaw = px, py, pz, pyaw
                        saved_mode = "manual_anchor"
                        saved_elev = "fixed_altitude"
                        saved_fixed_alt = pz
            except Exception:
                pass

    # Enforce locked base_anchor_z per Parcel License (no forced 200m banding for personal users;
    # switching to any 2nd/3rd scene within the same license's ±30m slot aligns automatically).
    if matched_lic is not None and matched_lic["base_anchor_z"] is not None:
        locked_base_z = matched_lic["base_anchor_z"]
        saved_az = locked_base_z
        saved_fixed_alt = locked_base_z
        saved_elev = "fixed_altitude"
        saved_mode = "manual_anchor"
    else:
        _upsert_parcel_license(
            db,
            license_id=matched_lic["id"] if matched_lic is not None else None,
            avatar_uuid=identity.avatar_uuid,
            avatar_name=identity.username,
            gateway_id=gw_id,
            region_name=target_region,
            parcel_id=target_parcel,
            base_anchor_z=req_z,
            plan_tier=matched_lic["plan_tier"] if matched_lic is not None else scene_tier,
        )

    # Atomically disable any previous active binding for this scene elsewhere,
    # AND disable any OTHER scene's active binding owned by THIS SAME avatar/gateway
    # on the same region/parcel AND same floor altitude (< 25m).
    # Different avatars (e.g. marisafeila and fashiona) or different sky floors
    # remain active simultaneously; the Viewer displays the nearest layer beneath each avatar.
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

    # Disable any OTHER scene's active binding on the same region/parcel if:
    # (a) it is owned by THIS SAME avatar/gateway, OR
    # (b) its vertical altitude is within 60m of the newly rezzed scene (minimum 60m vertical floor separation!).
    # This prevents Admin-bound scenes and Avatar-rezzed scenes from fighting on the same floor while still
    # allowing multi-story skyboxes separated by >= 60m vertically.
    new_rez_z = float(saved_fixed_alt if saved_fixed_alt is not None else (saved_az or 0.0))
    other_active = (
        db.query(RegionBinding)
        .filter(
            RegionBinding.scene_id != scene.id,
            RegionBinding.enabled.is_(True),
        )
        .all()
    )
    for row in other_active:
        row_region = (row.region_name or "").strip().lower()
        row_parcel = (row.parcel_id or "").strip().lower()
        same_slot = (
            (row_region == target_region.lower() or row_region == "")
            and (row_parcel == target_parcel.lower() or row_parcel == "")
        )
        if not same_slot:
            continue
        row_z = float(row.fixed_altitude_m if row.fixed_altitude_m is not None else (row.anchor_z or 0.0))
        too_close_vertically = abs(row_z - new_rez_z) < 60.0
        if row.gateway_id == gw_id or too_close_vertically:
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
            anchor_x=saved_ax,
            anchor_y=saved_ay,
            anchor_z=saved_az,
            placement_mode=saved_mode,
            rotation_yaw_deg=saved_yaw,
            elevation_mode=saved_elev,
            fixed_altitude_m=saved_fixed_alt,
            hide_outside_parcel=body.hide_outside_parcel,
            enabled=True,
        )
        db.add(target_row)
    else:
        target_row.gateway_id = gw_id
        target_row.region_corner = body.region_corner.strip()
        existing_has_custom_placement = (
            (target_row.placement_mode or "") == "manual_anchor"
            or abs(float(target_row.anchor_x or 0.0)) > 1e-6
            or abs(float(target_row.anchor_y or 0.0)) > 1e-6
            or abs(float(target_row.anchor_z or 0.0)) > 1e-6
            or abs(float(target_row.rotation_yaw_deg or 0.0)) > 1e-6
            or target_row.fixed_altitude_m is not None
        )
        existing_z = float(target_row.fixed_altitude_m if target_row.fixed_altitude_m is not None else (target_row.anchor_z or 0.0))
        keep_existing_in_place = (
            existing_has_custom_placement
            and (is_default_zero_placement or (is_viewer_default_rez and abs(req_z - existing_z) < 60.0))
        )
        if not keep_existing_in_place:
            target_row.anchor_x = saved_ax
            target_row.anchor_y = saved_ay
            target_row.anchor_z = saved_az
            target_row.placement_mode = saved_mode
            target_row.rotation_yaw_deg = saved_yaw
            target_row.elevation_mode = saved_elev
            target_row.fixed_altitude_m = saved_fixed_alt
        target_row.hide_outside_parcel = body.hide_outside_parcel
        target_row.enabled = True

    db.commit()
    db.refresh(target_row)
    if not paid:
        _attach_trial_binding(db, identity, target_row.id)
    return {
        "scene_id": scene.id,
        "scene_title": scene.title,
        "avatar_name": identity.username,
        "avatar_uuid": identity.avatar_uuid,
        "paid": paid,
        "trial": trial,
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
    keep_model_ids: list[str] | None = None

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
    # Resolve the caller's own active binding for this scene+region first,
    # then fall back to any matching binding in the region/corner.
    gw_id = _avatar_gateway_id(db, identity)
    binding = (
        db.query(RegionBinding)
        .filter(
            RegionBinding.scene_id == scene.id,
            RegionBinding.gateway_id == gw_id,
            RegionBinding.enabled.is_(True),
        )
        .order_by(RegionBinding.id.desc())
        .first()
    )
    if binding is None:
        binding = _resolve_scene_region_binding(db, scene.id, region_name, region_corner, parcel_uuid)
    if binding is None:
        raise HTTPException(status_code=403, detail="No unambiguous active InRealm binding for this exact region/corner")
    # Allow the avatar who rezzed this binding (or owns the private scene) to save its env/placement;
    # never allow another avatar to overwrite a personal avatar-owned binding, even with region/parcel grants.
    binding_gw = db.query(GatewayCredential).filter(GatewayCredential.id == binding.gateway_id).one_or_none()
    if (
        binding_gw is not None
        and (binding_gw.owner_id or "").startswith("avatar:")
        and binding_gw.owner_id != f"avatar:{identity.avatar_uuid}"
    ):
        raise HTTPException(status_code=403, detail="Cannot modify another avatar's active scene binding")
    is_binding_owner = (binding.gateway_id == gw_id) or ((scene.owner_id or "") == f"avatar:{identity.avatar_uuid}")
    if not is_binding_owner:
        _require_scene_binding_build_access(db, binding, identity)
    if binding is not None:
        if body.anchor_x is not None:
            binding.anchor_x = body.anchor_x
        if body.anchor_y is not None:
            binding.anchor_y = body.anchor_y
        if body.anchor_z is not None:
            cur_z = float(binding.fixed_altitude_m if binding.fixed_altitude_m is not None else (binding.anchor_z or 0.0))
            lic = _find_matching_parcel_license(db, identity.avatar_uuid, binding.region_name or "", binding.parcel_id or "", cur_z)
            base_z = lic["base_anchor_z"] if (lic is not None and lic["base_anchor_z"] is not None) else cur_z
            if lic is None or lic["base_anchor_z"] is None:
                _upsert_parcel_license(
                    db,
                    license_id=lic["id"] if lic is not None else None,
                    avatar_uuid=identity.avatar_uuid,
                    avatar_name=identity.username,
                    gateway_id=binding.gateway_id,
                    region_name=binding.region_name or "",
                    parcel_id=binding.parcel_id or "",
                    base_anchor_z=base_z,
                    plan_tier=lic["plan_tier"] if lic is not None else "full",
                )
            if abs(float(body.anchor_z) - base_z) > ALTITUDE_FINE_TUNE_MAX_M:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=(
                        f"当前 Parcel License 基准高度已锁定在 Z={base_z:.1f}m（允许微调 ±{ALTITUDE_FINE_TUNE_MAX_M:.0f}m）。"
                        "如需大幅改变高度，请改绑（L$0）或新增 Parcel License。"
                    ),
                )
            binding.anchor_z = body.anchor_z
            binding.elevation_mode = "fixed_altitude"
            binding.fixed_altitude_m = body.anchor_z
            binding.placement_mode = "manual_anchor"
        if body.rotation_yaw_deg is not None:
            binding.rotation_yaw_deg = body.rotation_yaw_deg
        updated_binding = binding

    has_pos_update = any(v is not None for v in (body.anchor_x, body.anchor_y, body.anchor_z, body.rotation_yaw_deg))
    if (has_pos_update or body.env_settings is not None or body.audio_stream_url is not None or body.keep_model_ids is not None) and scene.current_revision >= 1:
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
            if has_pos_update and updated_binding is not None:
                manifest["placement"] = {
                    "anchor_x": float(updated_binding.anchor_x or 0.0),
                    "anchor_y": float(updated_binding.anchor_y or 0.0),
                    "anchor_z": float(updated_binding.fixed_altitude_m if updated_binding.fixed_altitude_m is not None else (updated_binding.anchor_z or 0.0)),
                    "rotation_yaw_deg": float(updated_binding.rotation_yaw_deg or 0.0),
                }
            if body.env_settings is not None:
                manifest["env_settings"] = body.env_settings
            if body.audio_stream_url is not None:
                manifest["audio_stream_url"] = body.audio_stream_url
            if body.keep_model_ids is not None and isinstance(manifest.get("content"), dict) and isinstance(manifest["content"].get("models"), list):
                keep_set = {str(mid) for mid in body.keep_model_ids if mid}
                manifest["content"]["models"] = [
                    m for m in manifest["content"]["models"]
                    if isinstance(m, dict) and str(m.get("id") or "") in keep_set
                ]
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


class TerminalPaymentRequest(BaseModel):
    external_tx_id: str = Field(min_length=4, max_length=128)
    avatar_uuid: str = Field(min_length=8, max_length=64)
    avatar_name: str = Field(min_length=1, max_length=128)
    amount_linden: int = Field(ge=1, le=1000000)
    plan: str = Field(default="rez_7d", max_length=32)


_SEEN_TERMINAL_TX_IDS: set[str] = set()


@router.post("/provisioning/terminal-payment")
def provisioning_terminal_payment(
    body: TerminalPaymentRequest,
    db: Session = Depends(get_db),
    x_provisioning_key: str | None = Header(default=None, alias="X-Provisioning-Key"),
) -> dict[str, Any]:
    """Receive an authenticated L$ payment callback from the owner's in-world SL payment terminal."""
    from ..config import PROVISIONING_KEY
    import hmac, os

    if not PROVISIONING_KEY or not x_provisioning_key or not hmac.compare_digest(x_provisioning_key.strip(), PROVISIONING_KEY):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid provisioning key")

    tx_id = body.external_tx_id.strip()
    norm = _normalize_avatar_name(body.avatar_name)
    if not norm:
        raise HTTPException(status_code=400, detail="Invalid avatar_name")

    if tx_id in _SEEN_TERMINAL_TX_IDS:
        row = db.query(InRealmSceneAllowedAvatar).filter(InRealmSceneAllowedAvatar.avatar_name == norm).one_or_none()
        return {
            "ok": True,
            "duplicate": True,
            "avatar_name": norm,
            "plan": body.plan,
            "paid_balance_linden": int(row.paid_balance_linden or 0) if row else 0,
            "viewer_key": os.getenv("INREALM_VIEWER_SECRET", "").strip(),
        }

    row = db.query(InRealmSceneAllowedAvatar).filter(InRealmSceneAllowedAvatar.avatar_name == norm).one_or_none()
    if row is None:
        row = InRealmSceneAllowedAvatar(
            avatar_name=norm,
            label="",
            max_concurrent_scenes=1,
            paid_balance_linden=int(body.amount_linden),
            auto_bill_enabled=True,
        )
        db.add(row)
    else:
        row.paid_balance_linden = int(row.paid_balance_linden or 0) + int(body.amount_linden)

    # Re-enable any paused bindings for this avatar on rez plan payment
    if body.plan.startswith("rez_"):
        db.query(RegionBinding).filter(RegionBinding.enabled.is_(False)).all()

    db.commit()
    db.refresh(row)
    if len(_SEEN_TERMINAL_TX_IDS) > 5000:
        _SEEN_TERMINAL_TX_IDS.clear()
    _SEEN_TERMINAL_TX_IDS.add(tx_id)

    viewer_key = os.getenv("INREALM_VIEWER_SECRET", "").strip()
    email_sent = _send_resend_payment_email(
        db=db,
        avatar_name=row.avatar_name,
        amount_linden=int(body.amount_linden),
        paid_balance_linden=int(row.paid_balance_linden or 0),
        tx_id=tx_id,
        plan=body.plan,
        viewer_key=viewer_key,
    )
    return {
        "ok": True,
        "duplicate": False,
        "avatar_name": row.avatar_name,
        "plan": body.plan,
        "paid_balance_linden": int(row.paid_balance_linden or 0),
        "viewer_key": viewer_key,
        "email_sent": email_sent,
    }


class MarketplaceOrderRequest(BaseModel):
    order_id: str = Field(min_length=2, max_length=128)
    buyer_uuid: str = Field(default="", max_length=64)
    buyer_name: str = Field(min_length=1, max_length=128)
    amount_linden: int = Field(ge=1, le=1000000)
    product_id: str = Field(default="", max_length=64)
    plan: str = Field(default="marketplace_topup", max_length=32)


_SEEN_MP_ORDER_IDS: set[str] = set()
_PENDING_IM_NOTIFICATIONS: list[dict[str, Any]] = []


@router.post("/provisioning/marketplace-ans")
def provisioning_marketplace_ans(
    body: MarketplaceOrderRequest,
    db: Session = Depends(get_db),
    x_provisioning_key: str | None = Header(default=None, alias="X-Provisioning-Key"),
) -> dict[str, Any]:
    """Receive an SL Marketplace order notification (ANS/relay) and sync L$ balance into the unified ledger."""
    from ..config import PROVISIONING_KEY
    import hmac, os

    if not PROVISIONING_KEY or not x_provisioning_key or not hmac.compare_digest(x_provisioning_key.strip(), PROVISIONING_KEY):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid provisioning key")

    order_key = f"mp:{body.order_id.strip()}"
    norm = _normalize_avatar_name(body.buyer_name)
    if not norm:
        raise HTTPException(status_code=400, detail="Invalid buyer_name")

    if order_key in _SEEN_MP_ORDER_IDS:
        row = db.query(InRealmSceneAllowedAvatar).filter(InRealmSceneAllowedAvatar.avatar_name == norm).one_or_none()
        return {
            "ok": True,
            "duplicate": True,
            "order_id": body.order_id,
            "avatar_name": norm,
            "paid_balance_linden": int(row.paid_balance_linden or 0) if row else 0,
        }

    row = db.query(InRealmSceneAllowedAvatar).filter(InRealmSceneAllowedAvatar.avatar_name == norm).one_or_none()
    if row is None:
        row = InRealmSceneAllowedAvatar(
            avatar_name=norm,
            label="",
            max_concurrent_scenes=1,
            paid_balance_linden=int(body.amount_linden),
            auto_bill_enabled=True,
        )
        db.add(row)
    else:
        row.paid_balance_linden = int(row.paid_balance_linden or 0) + int(body.amount_linden)

    db.commit()
    db.refresh(row)

    if len(_SEEN_MP_ORDER_IDS) > 5000:
        _SEEN_MP_ORDER_IDS.clear()
    _SEEN_MP_ORDER_IDS.add(order_key)

    viewer_key = os.getenv("INREALM_VIEWER_SECRET", "").strip()
    if body.buyer_uuid.strip():
        _PENDING_IM_NOTIFICATIONS.append({
            "order_id": body.order_id,
            "avatar_uuid": body.buyer_uuid.strip(),
            "avatar_name": row.avatar_name,
            "amount_linden": int(body.amount_linden),
            "plan": body.plan,
            "paid_balance_linden": int(row.paid_balance_linden or 0),
            "viewer_key": viewer_key if not body.plan.startswith("showroom_") else "",
        })
        if len(_PENDING_IM_NOTIFICATIONS) > 200:
            del _PENDING_IM_NOTIFICATIONS[:-200]

    return {
        "ok": True,
        "duplicate": False,
        "order_id": body.order_id,
        "avatar_name": row.avatar_name,
        "plan": body.plan,
        "paid_balance_linden": int(row.paid_balance_linden or 0),
    }


@router.get("/provisioning/pending-notifications")
def provisioning_pending_notifications(
    x_provisioning_key: str | None = Header(default=None, alias="X-Provisioning-Key"),
) -> dict[str, Any]:
    """Drain queued SL Marketplace IM delivery notifications for the in-world terminal to send."""
    from ..config import PROVISIONING_KEY
    import hmac

    if not PROVISIONING_KEY or not x_provisioning_key or not hmac.compare_digest(x_provisioning_key.strip(), PROVISIONING_KEY):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid provisioning key")

    items = list(_PENDING_IM_NOTIFICATIONS)
    _PENDING_IM_NOTIFICATIONS.clear()
    return {"ok": True, "notifications": items}


class KeyLookupRequest(BaseModel):
    avatar_uuid: str = Field(min_length=8, max_length=64)
    avatar_name: str = Field(min_length=1, max_length=128)


@router.post("/provisioning/lookup-key")
def provisioning_lookup_key(
    body: KeyLookupRequest,
    db: Session = Depends(get_db),
    x_provisioning_key: str | None = Header(default=None, alias="X-Provisioning-Key"),
) -> dict[str, Any]:
    """Allow an authorized avatar who tapped the in-world ATM to recover their Viewer Key via IM."""
    from ..config import PROVISIONING_KEY
    import hmac, os

    if not PROVISIONING_KEY or not x_provisioning_key or not hmac.compare_digest(x_provisioning_key.strip(), PROVISIONING_KEY):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid provisioning key")

    norm = _normalize_avatar_name(body.avatar_name)
    if not norm:
        raise HTTPException(status_code=400, detail="Invalid avatar_name")

    row = db.query(InRealmSceneAllowedAvatar).filter(InRealmSceneAllowedAvatar.avatar_name == norm).one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="No active InRealm account found for this avatar")

    return {
        "ok": True,
        "avatar_name": row.avatar_name,
        "paid_balance_linden": int(row.paid_balance_linden or 0),
        "viewer_key": os.getenv("INREALM_VIEWER_SECRET", "").strip(),
    }



def _send_resend_payment_email(
    *,
    db: Session,
    avatar_name: str,
    amount_linden: int,
    paid_balance_linden: int,
    tx_id: str,
    plan: str,
    viewer_key: str,
    explicit_email: str = "",
) -> bool:
    """Send bilingual payment confirmation & Viewer Key email via Resend if configured."""
    import logging, os, urllib.request
    from sqlalchemy import text as sa_text

    log = logging.getLogger("inrealm.email")
    api_key = os.getenv("RESEND_API_KEY", "").strip()
    from_email = os.getenv("RESEND_FROM_EMAIL", "").strip()
    if not api_key or not from_email:
        log.info("Resend not configured (RESEND_API_KEY / RESEND_FROM_EMAIL missing); skipping payment email")
        return False

    to_email = explicit_email.strip()
    if not to_email:
        # Look up email from imago_users if sharing the same Postgres database.
        norm = _normalize_avatar_name(avatar_name)
        dotted = norm.replace(" ", ".")
        try:
            res = db.execute(
                sa_text(
                    "SELECT email FROM imago_users "
                    "WHERE lower(avatar_name) = :n OR lower(inrealm_username) = :d "
                    "OR lower(display_name) = :n LIMIT 1"
                ),
                {"n": norm, "d": dotted},
            ).first()
            if res and res[0]:
                to_email = str(res[0]).strip()
        except Exception as exc:
            log.info("Email lookup from imago_users skipped: %s", exc)

    if not to_email or "@" not in to_email:
        log.info("No email found for avatar=%s; skipping payment email", avatar_name)
        return False

    paid_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    is_showroom = plan.startswith("showroom_")
    if is_showroom:
        subject = "[InRealm Showroom] Payment Received — Creator Account Ready / 充值成功：展厅使用说明"
        body_text = (
            f"Hi {avatar_name},\n\n"
            f"Thank you for your payment on the SL Showroom Creator Terminal!\n"
            f"Amount Paid: L${amount_linden}\n"
            f"Current Balance: L${paid_balance_linden}\n"
            f"Transaction ID: {tx_id}\n"
            f"Date: {paid_at}\n\n"
            f"Start uploading: https://inrealm.cc/showroom/creator\n\n"
            f"---\n\n"
            f"你好，{avatar_name}：\n"
            f"感谢你在 SL Showroom Creator 充值机完成充值！\n"
            f"本次充值：L${amount_linden} | 当前余额：L${paid_balance_linden}\n"
            f"打开 https://inrealm.cc/showroom/creator 登录上传作品（同一账号可直接登录 https://inrealm.cc）。\n"
        )
    else:
        subject = "[InRealm] Payment Received — Your Viewer Key & Quick Start Guide / 充值成功：你的 Viewer Key 与使用说明"
        body_text = (
            f"Hi {avatar_name},\n\n"
            f"Thank you for your payment on the InRealm Scene Terminal!\n"
            f"Amount Paid: L${amount_linden}\n"
            f"Current Balance: L${paid_balance_linden}\n"
            f"Transaction ID: {tx_id}\n"
            f"Date: {paid_at}\n\n"
            f"--- Your Viewer Key ---\n{viewer_key}\n\n"
            f"How to Use (One-Time Setup):\n"
            f"1. Open InRealm SL Hybrid Viewer and log in with {avatar_name}.\n"
            f"2. Open InRealm Controls -> Scene tab.\n"
            f"3. Paste your Viewer Key into Key: and click Save.\n"
            f"4. Click Refresh -> Rez Scene / Load Scene.\n"
            f"5. Use 编辑器 (Ctrl+Shift+B) -> Whole Scene -> Save to Scene.\n\n"
            f"Note: Expired Rez scenes pause live display and remain saved free for 14 days.\n\n"
            f"---\n\n"
            f"你好，{avatar_name}：\n"
            f"感谢你在 InRealm 场景用户充值机完成充值！\n"
            f"本次充值：L${amount_linden} | 当前余额：L${paid_balance_linden}\n\n"
            f"你的专属 Viewer Key（请勿泄露）：\n{viewer_key}\n\n"
            f"使用方法：打开 InRealm Controls -> Scene -> 粘贴到 Key: 点 Save -> Refresh -> Rez Scene。\n"
            f"Rez 到期后线上展示暂停，已保存场景免费保留 14 天，也可选择低价长期保留。\n"
        )

    payload = json.dumps({
        "from": from_email,
        "to": [to_email],
        "subject": subject,
        "text": body_text,
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "InRealm2-Cloud/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            log.info("Payment email sent to %s (status=%s)", to_email, resp.status)
            return 200 <= resp.status < 300
    except Exception as exc:
        log.warning("Failed to send payment email to %s: %s", to_email, exc)
        return False


class ParcelSlotRequest(BaseModel):
    region_name: str = Field(default="", max_length=128)
    region_corner: str = Field(default="", max_length=128)
    parcel_uuid: str = Field(default="", max_length=64)


@router.post("/parcels/change")
def change_active_parcel(
    body: ParcelSlotRequest,
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Move the avatar's active scene binding from an old parcel to the current parcel (free)."""
    _require_scene_rez_avatar(db, identity)
    target_region = body.region_name.strip()
    target_parcel = _parcel_uuid(body.parcel_uuid) if body.parcel_uuid.strip() else ""
    if not target_region:
        raise HTTPException(status_code=400, detail="region_name is required")

    gw_id = _avatar_gateway_id(db, identity)
    current = (
        db.query(RegionBinding)
        .filter(RegionBinding.gateway_id == gw_id, RegionBinding.enabled.is_(True))
        .order_by(RegionBinding.id.desc())
        .first()
    )
    if current is None:
        return {
            "ok": True,
            "moved": False,
            "region_name": target_region,
            "parcel_id": target_parcel,
            "message": "No active parcel yet; you can Rez Scene directly on this parcel.",
        }

    old_region = current.region_name
    old_parcel = current.parcel_id
    # Disable any conflicting enabled binding on the target slot.
    for other in (
        db.query(RegionBinding)
        .filter(RegionBinding.id != current.id, RegionBinding.enabled.is_(True))
        .all()
    ):
        o_reg = (other.region_name or "").strip().lower()
        o_par = (other.parcel_id or "").strip().lower()
        if (o_reg == target_region.lower() or o_reg == "") and (o_par == target_parcel.lower() or o_par == ""):
            other.enabled = False

    current.region_name = target_region
    current.region_corner = body.region_corner.strip()
    current.parcel_id = target_parcel
    db.commit()
    db.refresh(current)
    return {
        "ok": True,
        "moved": True,
        "scene_id": current.scene_id,
        "from_region": old_region,
        "from_parcel": old_parcel,
        "to_region": current.region_name,
        "to_parcel": current.parcel_id,
        "binding": _binding_summary(current),
    }


@router.post("/parcels/pay-slot")
def pay_for_additional_parcel(
    body: ParcelSlotRequest,
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Pay L$ from the user's InRealm scene balance to unlock +1 concurrent parcel slot."""
    _require_scene_rez_avatar(db, identity)
    row = _get_allowed_avatar_row(db, identity)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="No L$ balance record found. Please top up at the pink InRealm ATM first.",
        )
    cost = max(0, int(row.price_linden_per_week_scene or 65))
    balance = int(row.paid_balance_linden or 0)
    if balance < cost:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail=f"Insufficient L$ balance (need L${cost}, have L${balance}). Please top up at the pink InRealm ATM first.",
        )

    row.paid_balance_linden = balance - cost
    row.max_concurrent_scenes = max(1, int(row.max_concurrent_scenes or 1)) + 1
    row.last_billed_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(row)

    gw_id = _avatar_gateway_id(db, identity)
    active_count = (
        db.query(RegionBinding)
        .filter(RegionBinding.gateway_id == gw_id, RegionBinding.enabled.is_(True))
        .count()
    )
    return {
        "ok": True,
        "charged_linden": cost,
        "paid_balance_linden": row.paid_balance_linden,
        "max_concurrent_scenes": row.max_concurrent_scenes,
        "active_parcels": active_count,
        "region_name": body.region_name.strip(),
        "parcel_id": body.parcel_uuid.strip(),
    }


class DirectPayRequest(BaseModel):
    amount_linden: int = Field(ge=1, le=1000000)
    region_name: str = Field(default="", max_length=128)
    parcel_uuid: str = Field(default="", max_length=64)


@router.post("/parcels/direct-pay")
def record_direct_viewer_pay(
    body: DirectPayRequest,
    identity: SLIdentity = Depends(require_sl_avatar_or_unsigned),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Bind the paying SL avatar, credit L$, unlock parcel access, and return their Viewer Key."""
    from sqlalchemy import text

    avatar_name = (identity.username or identity.avatar_uuid).strip()
    row = _get_allowed_avatar_row(db, identity)
    gw_id = _avatar_gateway_id(db, identity)
    active_count = (
        db.query(RegionBinding)
        .filter(RegionBinding.gateway_id == gw_id, RegionBinding.enabled.is_(True))
        .count()
    )
    if row is None:
        row = InRealmSceneAllowedAvatar(
            avatar_name=avatar_name,
            label=f"Viewer direct pay ({identity.avatar_uuid[:8]})",
            price_linden_per_week_scene=65,
            max_concurrent_scenes=1,
            paid_balance_linden=body.amount_linden,
            auto_bill_enabled=True,
            last_billed_at=datetime.now(timezone.utc),
        )
        db.add(row)
    else:
        row.paid_balance_linden = int(row.paid_balance_linden or 0) + body.amount_linden
        if active_count >= max(1, int(row.max_concurrent_scenes or 1)):
            row.max_concurrent_scenes = active_count + 1
        row.last_billed_at = datetime.now(timezone.utc)

    # Clear any trial timer so paid user is never auto-derezzed.
    _ensure_trial_table(db)
    db.execute(text("DELETE FROM inrealm_scene_trials WHERE avatar_uuid = :u"), {"u": identity.avatar_uuid})
    db.commit()
    db.refresh(row)

    viewer_key = os.getenv("INREALM_VIEWER_SECRET", "").strip()
    return {
        "ok": True,
        "avatar_name": row.avatar_name,
        "avatar_uuid": identity.avatar_uuid,
        "credited_linden": body.amount_linden,
        "paid_balance_linden": row.paid_balance_linden,
        "max_concurrent_scenes": row.max_concurrent_scenes,
        "price_linden_per_week_scene": row.price_linden_per_week_scene,
        "viewer_key": viewer_key,
    }


class SavePrivateSceneRequest(BaseModel):
    title: str = Field(min_length=1, max_length=128)
    source_scene_id: str = Field(default="", max_length=128)
    region_name: str = Field(default="", max_length=128)
    parcel_uuid: str = Field(default="", max_length=64)
    anchor_x: float = 0.0
    anchor_y: float = 0.0
    anchor_z: float = 0.0
    rotation_yaw_deg: float = 0.0
    audio_stream_url: str = Field(default="", max_length=1024)
    env_settings: dict[str, Any] = Field(default_factory=dict)
    visibility: str = Field(default="private", pattern="^(private|public)$")
    ground_type: str = Field(default="ocean", max_length=64)
    models: list[dict[str, Any]] = Field(default_factory=list)


@router.post("/scenes/save-private", status_code=status.HTTP_201_CREATED)
def save_as_private_scene(
    body: SavePrivateSceneRequest,
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Save the current scene configuration as a new private scene owned by this SL avatar."""
    from ..models import RevisionAsset
    from ..security import new_opaque_id

    _require_scene_rez_avatar(db, identity)
    target_visibility = (body.visibility or "private").strip().lower()
    if target_visibility == "public":
        if _avatar_role(db, identity) != "creator":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only Creator accounts can save as a Public Scene; regular users can save as Private Scene",
            )
    else:
        target_visibility = "private"
    clean_title = body.title.strip()
    existing_pub: Scene | None = None
    if target_visibility == "public":
        existing_pub = (
            db.query(Scene)
            .filter(Scene.visibility == "public", Scene.title == clean_title)
            .order_by(Scene.updated_at.desc())
            .first()
        )
    new_scene_id = existing_pub.id if existing_pub is not None else new_opaque_id("scene_")
    owner_key = f"avatar:{identity.avatar_uuid}"

    manifest: dict[str, Any] = {
        "format": "inrealm-scene-pack",
        "formatVersion": 1,
        "scene": {"id": new_scene_id, "title": clean_title},
        "content": {"models": []},
    }
    source_assets: list[Any] = []
    if body.source_scene_id.strip():
        src_scene = db.query(Scene).filter(Scene.id == body.source_scene_id.strip()).one_or_none()
        if src_scene is not None and src_scene.current_revision >= 1:
            src_rev = (
                db.query(SceneRevision)
                .filter(SceneRevision.scene_id == src_scene.id, SceneRevision.revision_number == src_scene.current_revision)
                .one_or_none()
            )
            if src_rev is not None:
                manifest = json.loads(src_rev.manifest_json or "{}")
                if isinstance(manifest.get("scene"), dict):
                    manifest["scene"]["id"] = new_scene_id
                    manifest["scene"]["title"] = clean_title
                source_assets = db.query(RevisionAsset).filter(RevisionAsset.revision_id == src_rev.id).all()

    manifest["env_settings"] = body.env_settings
    if body.ground_type and not manifest.get("ground_type"):
        manifest["ground_type"] = body.ground_type
    if body.audio_stream_url:
        manifest["audio_stream_url"] = body.audio_stream_url
    manifest["placement"] = {
        "anchor_x": body.anchor_x,
        "anchor_y": body.anchor_y,
        "anchor_z": body.anchor_z,
        "rotation_yaw_deg": body.rotation_yaw_deg,
    }

    uploaded_assets_map: dict[str, dict[str, Any]] = {}
    if body.models:
        manifest_models: list[dict[str, Any]] = []
        for idx, m in enumerate(body.models):
            apath = str(m.get("asset") or m.get("asset_path") or "").strip()
            if not apath:
                continue
            pos = m.get("position") or [0.0, 0.0, 0.0]
            rot = m.get("rotation") or [0.0, 0.0, 0.0, 1.0]
            scl = m.get("scale") or [1.0, 1.0, 1.0]
            manifest_models.append({
                "id": str(m.get("id") or f"glb_{idx + 1}"),
                "name": str(m.get("name") or apath.rsplit("/", 1)[-1]),
                "asset": apath,
                "position": [float(pos[0]), float(pos[1]), float(pos[2])],
                "rotation": [float(rot[0]), float(rot[1]), float(rot[2]), float(rot[3])],
                "scale": [float(scl[0]), float(scl[1]), float(scl[2])],
            })
            sha = str(m.get("sha256") or "").strip()
            sz = int(m.get("size_bytes") or 0)
            if sha:
                uploaded_assets_map[apath] = {
                    "asset_path": apath,
                    "sha256": sha,
                    "size_bytes": sz,
                    "media_type": "model/gltf-binary",
                }
        manifest["content"] = {"models": manifest_models}

    if existing_pub is not None:
        scene = existing_pub
        next_rev_num = int(scene.current_revision or 0) + 1
        scene.current_revision = next_rev_num
        scene.status = "published"
        scene.description = f"Public scene updated by {identity.username}"
        scene.updated_at = datetime.now(timezone.utc)
        db.flush()
    else:
        next_rev_num = 1
        scene = Scene(
            id=new_scene_id,
            owner_id=owner_key,
            title=clean_title,
            description=f"{'Public' if target_visibility == 'public' else 'Private'} scene saved by {identity.username}",
            visibility=target_visibility,
            status="published",
            current_revision=1,
        )
        db.add(scene)
        db.flush()

    rev = SceneRevision(
        scene_id=scene.id,
        revision_number=next_rev_num,
        manifest_json=json.dumps(manifest, ensure_ascii=False),
    )
    db.add(rev)
    db.flush()

    from ..models import Asset
    registered_paths: set[str] = set()
    for apath, info in uploaded_assets_map.items():
        registered_paths.add(apath)
        existing_a = (
            db.query(Asset)
            .filter(Asset.scene_id == scene.id, Asset.asset_path == apath)
            .one_or_none()
        )
        if existing_a is None:
            db.add(Asset(
                scene_id=scene.id,
                asset_path=apath,
                sha256=info["sha256"],
                size_bytes=info["size_bytes"],
                media_type=info["media_type"],
            ))
        else:
            existing_a.sha256 = info["sha256"]
            existing_a.size_bytes = info["size_bytes"]
        db.add(RevisionAsset(
            revision_id=rev.id,
            asset_path=apath,
            sha256=info["sha256"],
            size_bytes=info["size_bytes"],
            media_type=info["media_type"],
        ))
    for asset in source_assets:
        if asset.asset_path in registered_paths:
            continue
        db.add(RevisionAsset(
            revision_id=rev.id,
            asset_path=asset.asset_path,
            sha256=asset.sha256,
            size_bytes=asset.size_bytes,
            media_type=asset.media_type,
        ))

    existing_grant = (
        db.query(SceneAvatarGrant)
        .filter(
            SceneAvatarGrant.scene_id == scene.id,
            SceneAvatarGrant.avatar_uuid == identity.avatar_uuid,
        )
        .one_or_none()
    )
    if existing_grant is None:
        db.add(SceneAvatarGrant(
            id=new_opaque_id("sag_"),
            scene_id=scene.id,
            avatar_uuid=identity.avatar_uuid,
            granted_by_owner_id=owner_key,
            enabled=True,
        ))
    else:
        existing_grant.enabled = True

    # Automatically bind the newly saved private scene to the current region/parcel
    # (replacing the caller's old binding on this slot & floor) so it doesn't revert
    # back to the previous scene's height and settings a moment later.
    target_region = body.region_name.strip()
    target_parcel = _parcel_uuid(body.parcel_uuid) if body.parcel_uuid.strip() else ""
    if target_region:
        gw_id = _avatar_gateway_id(db, identity)
        other_active = (
            db.query(RegionBinding)
            .filter(RegionBinding.gateway_id == gw_id, RegionBinding.enabled.is_(True))
            .all()
        )
        for row in other_active:
            row_region = (row.region_name or "").strip().lower()
            row_parcel = (row.parcel_id or "").strip().lower()
            same_slot = (
                (row_region == target_region.lower() or row_region == "")
                and (row_parcel == target_parcel.lower() or row_parcel == "")
            )
            if not same_slot:
                continue
            row_alt = float(row.fixed_altitude_m if row.fixed_altitude_m is not None else (row.anchor_z or 0.0))
            if abs(row_alt - float(body.anchor_z or 0.0)) < 25.0 or row.scene_id == body.source_scene_id.strip():
                row.enabled = False
        db.add(RegionBinding(
            gateway_id=gw_id,
            scene_id=scene.id,
            region_name=target_region,
            region_corner="",
            parcel_id=target_parcel,
            anchor_x=body.anchor_x,
            anchor_y=body.anchor_y,
            anchor_z=body.anchor_z,
            placement_mode="manual_anchor",
            rotation_yaw_deg=body.rotation_yaw_deg,
            elevation_mode="fixed_altitude",
            fixed_altitude_m=body.anchor_z,
            hide_outside_parcel=True,
            enabled=True,
        ))

    db.commit()
    return {
        "ok": True,
        "scene_id": scene.id,
        "title": scene.title,
        "visibility": target_visibility,
        "revision_number": next_rev_num,
        "overwritten": existing_pub is not None,
        "status": "published",
        "current_revision": next_rev_num,
    }


def _delete_private_scene_impl(scene_id: str, identity: SLIdentity, db: Session) -> dict[str, Any]:
    scene = db.query(Scene).filter(Scene.id == scene_id).one_or_none()
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")
    if scene.visibility not in {"private", "unlisted"}:
        raise HTTPException(status_code=403, detail="Only private scenes can be deleted here")

    grant = (
        db.query(SceneAvatarGrant)
        .filter(
            SceneAvatarGrant.scene_id == scene.id,
            SceneAvatarGrant.avatar_uuid == identity.avatar_uuid,
            SceneAvatarGrant.enabled.is_(True),
        )
        .one_or_none()
    )
    if grant is None:
        raise HTTPException(status_code=403, detail="You do not have permission to delete this private scene")

    grant.enabled = False

    # Disable any active bindings belonging to this avatar's gateway (or all if no other grants remain)
    remaining_grants = (
        db.query(SceneAvatarGrant)
        .filter(
            SceneAvatarGrant.scene_id == scene.id,
            SceneAvatarGrant.enabled.is_(True),
        )
        .count()
    )
    gw_id = _avatar_gateway_id(db, identity)
    disabled_bindings = 0
    bindings_q = db.query(RegionBinding).filter(RegionBinding.scene_id == scene.id, RegionBinding.enabled.is_(True))
    if remaining_grants > 0:
        bindings_q = bindings_q.filter(RegionBinding.gateway_id == gw_id)
    for b in bindings_q.all():
        b.enabled = False
        disabled_bindings += 1

    if remaining_grants == 0:
        _hard_delete_scene(db, scene.id)
        db.commit()
        return {
            "ok": True,
            "scene_id": scene.id,
            "title": scene.title,
            "status": "deleted",
            "disabled_bindings": disabled_bindings,
            "remaining_grants": 0,
        }

    db.commit()
    return {
        "ok": True,
        "scene_id": scene.id,
        "title": scene.title,
        "status": scene.status,
        "disabled_bindings": disabled_bindings,
        "remaining_grants": remaining_grants,
    }


def _ensure_asset_library_table(db: Session) -> None:
    from sqlalchemy import text

    db.execute(text("""
        CREATE TABLE IF NOT EXISTS inrealm_asset_library (
            id TEXT PRIMARY KEY,
            owner_id TEXT NOT NULL,
            name TEXT NOT NULL,
            filename TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            media_type TEXT NOT NULL DEFAULT 'model/gltf-binary',
            created_at TEXT NOT NULL
        )
    """))
    db.commit()


class AssetLibraryRenameRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)


class ComposeSceneItem(BaseModel):
    asset_id: str = Field(min_length=1, max_length=128)
    position: list[float] = Field(default_factory=lambda: [0.0, 0.0, 0.0])
    rotation_yaw_deg: float = 0.0
    scale: float = Field(default=1.0, gt=0.0, le=100.0)


class ComposeSceneRequest(BaseModel):
    title: str = Field(min_length=1, max_length=128)
    description: str = Field(default="", max_length=512)
    visibility: str = Field(default="public", pattern="^(public|unlisted|private)$")
    ground_type: str = Field(default="forest_glade", max_length=64)
    capabilities: dict[str, bool] | None = None
    items: list[ComposeSceneItem] = Field(default_factory=list)


@router.get("/owner/asset-library")
def owner_list_asset_library(
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from sqlalchemy import text

    _ensure_asset_library_table(db)
    if owner_id == "local-owner":
        rows = db.execute(
            text("SELECT id, name, filename, sha256, size_bytes, media_type, created_at FROM inrealm_asset_library ORDER BY created_at DESC")
        ).fetchall()
    else:
        rows = db.execute(
            text("SELECT id, name, filename, sha256, size_bytes, media_type, created_at FROM inrealm_asset_library WHERE owner_id IN (:o, 'owner_builtin') ORDER BY created_at DESC"),
            {"o": owner_id},
        ).fetchall()
    return {
        "assets": [
            {
                "id": r[0],
                "name": r[1],
                "filename": r[2],
                "sha256": r[3],
                "size_bytes": int(r[4]),
                "media_type": r[5],
                "created_at": r[6],
            }
            for r in rows
        ]
    }


@router.post("/owner/asset-library", status_code=status.HTTP_201_CREATED)
async def owner_upload_asset_library(
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
    file: UploadFile = File(...),
    name: str = Form(default=""),
) -> dict[str, Any]:
    from sqlalchemy import text

    _ensure_asset_library_table(db)
    raw_filename = os.path.basename((file.filename or "model.glb").strip()) or "model.glb"
    data = await file.read(MAX_ASSET_BYTES + 1)
    if not data:
        raise HTTPException(status_code=422, detail="Uploaded GLB file is empty")
    if len(data) > MAX_ASSET_BYTES:
        raise HTTPException(status_code=413, detail=f"Asset exceeds {MAX_ASSET_BYTES} byte limit")
    if len(data) < 12 or data[:4] != b"glTF":
        raise HTTPException(status_code=422, detail="File must be a valid binary GLB (glTF 2.0)")

    digest = storage.sha256_bytes(data)
    stored_digest = storage.put_bytes(data)
    if stored_digest != digest:
        raise HTTPException(status_code=500, detail="Storage digest mismatch")

    display_name = name.strip() or os.path.splitext(raw_filename)[0] or "model"
    asset_id = new_opaque_id("lib_")
    now_iso = datetime.now(timezone.utc).isoformat()
    db.execute(
        text("""
            INSERT INTO inrealm_asset_library (id, owner_id, name, filename, sha256, size_bytes, media_type, created_at)
            VALUES (:id, :o, :n, :fn, :sha, :sz, :mt, :ts)
        """),
        {
            "id": asset_id,
            "o": owner_id,
            "n": display_name,
            "fn": raw_filename,
            "sha": digest,
            "sz": len(data),
            "mt": "model/gltf-binary",
            "ts": now_iso,
        },
    )
    db.commit()
    return {
        "id": asset_id,
        "name": display_name,
        "filename": raw_filename,
        "sha256": digest,
        "size_bytes": len(data),
        "media_type": "model/gltf-binary",
        "created_at": now_iso,
    }


@router.patch("/owner/asset-library/{asset_id}")
def owner_rename_asset_library(
    asset_id: str,
    body: AssetLibraryRenameRequest,
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from sqlalchemy import text

    _ensure_asset_library_table(db)
    new_name = body.name.strip()
    if not new_name:
        raise HTTPException(status_code=422, detail="Asset name cannot be empty")
    res = db.execute(
        text("UPDATE inrealm_asset_library SET name = :n WHERE id = :id AND owner_id IN (:o, 'owner_builtin')"),
        {"n": new_name, "id": asset_id, "o": owner_id},
    )
    db.commit()
    if res.rowcount == 0:
        raise HTTPException(status_code=404, detail="Asset not found")
    return {"ok": True, "id": asset_id, "name": new_name}


@router.delete("/owner/asset-library/{asset_id}")
def owner_delete_asset_library(
    asset_id: str,
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    from sqlalchemy import text

    _ensure_asset_library_table(db)
    res = db.execute(
        text("DELETE FROM inrealm_asset_library WHERE id = :id AND owner_id IN (:o, 'owner_builtin')"),
        {"id": asset_id, "o": owner_id},
    )
    db.commit()
    if res.rowcount == 0:
        raise HTTPException(status_code=404, detail="Asset not found")
    return {"ok": True, "id": asset_id}


@router.post("/owner/scenes/compose", status_code=status.HTTP_201_CREATED)
def owner_compose_scene(
    body: ComposeSceneRequest,
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Compose and publish a Scene from a base ground_type plus selected GLB library assets."""
    import math
    from sqlalchemy import text
    from ..models import Asset

    _ensure_asset_library_table(db)
    clean_title = body.title.strip()
    existing_pub: Scene | None = None
    if body.visibility == "public":
        existing_pub = (
            db.query(Scene)
            .filter(Scene.visibility == "public", Scene.title == clean_title)
            .order_by(Scene.updated_at.desc())
            .first()
        )
    scene_id = existing_pub.id if existing_pub is not None else new_opaque_id("scene_")

    # Look up selected GLB assets
    asset_ids = [item.asset_id for item in body.items]
    lib_by_id: dict[str, dict[str, Any]] = {}
    if asset_ids:
        rows = db.execute(
            text("SELECT id, name, filename, sha256, size_bytes, media_type FROM inrealm_asset_library WHERE owner_id IN (:o, 'owner_builtin')"),
            {"o": owner_id},
        ).fetchall()
        for r in rows:
            lib_by_id[r[0]] = {
                "id": r[0],
                "name": r[1],
                "filename": r[2],
                "sha256": r[3],
                "size_bytes": int(r[4]),
                "media_type": r[5],
            }
        missing = [aid for aid in asset_ids if aid not in lib_by_id]
        if missing:
            raise HTTPException(status_code=404, detail=f"Asset(s) not found in library: {', '.join(missing)}")

    models_manifest: list[dict[str, Any]] = []
    unique_assets: dict[str, dict[str, Any]] = {}
    for idx, item in enumerate(body.items, start=1):
        lib = lib_by_id[item.asset_id]
        safe_slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", lib["name"]).strip("_") or lib["id"]
        if not safe_slug.lower().endswith(".glb"):
            safe_slug += ".glb"
        asset_path = f"assets/models/{lib['id']}_{safe_slug}"
        unique_assets[asset_path] = {
            "path": asset_path,
            "sha256": lib["sha256"],
            "size_bytes": lib["size_bytes"],
            "media_type": lib["media_type"],
        }
        pos = (list(item.position) + [0.0, 0.0, 0.0])[:3]
        yaw_rad = math.radians(float(item.rotation_yaw_deg or 0.0))
        qz = round(math.sin(yaw_rad * 0.5), 6)
        qw = round(math.cos(yaw_rad * 0.5), 6)
        scl = float(item.scale or 1.0)
        models_manifest.append({
            "id": f"item_{idx}",
            "name": lib["name"],
            "asset": asset_path,
            "position": [float(pos[0]), float(pos[1]), float(pos[2])],
            "rotation": [0.0, 0.0, qz, qw],
            "scale": [scl, scl, scl],
        })

    gt = (body.ground_type or "forest_glade").strip()
    caps = body.capabilities or {
        "sky": True,
        "ocean": gt == "ocean",
        "river_lake": gt in ("stream_valley", "alpine_valley"),
        "season": False,
        "wind": False,
        "foliage_scale": False,
        "weather_rain": True,
        "weather_snow": True,
    }
    manifest = {
        "format": "inrealm-scene-pack",
        "formatVersion": 1,
        "scene": {"id": scene_id, "title": clean_title},
        "ground_type": gt,
        "capabilities": caps,
        "content": {"models": models_manifest},
    }

    if existing_pub is not None:
        scene = existing_pub
        next_rev = int(scene.current_revision or 0) + 1
        scene.current_revision = next_rev
        scene.status = "published"
        if body.description.strip():
            scene.description = body.description.strip()
        scene.updated_at = datetime.now(timezone.utc)
        db.flush()
    else:
        next_rev = 1
        scene = Scene(
            id=scene_id,
            owner_id=owner_id,
            title=clean_title,
            description=body.description.strip(),
            visibility=body.visibility,
            status="published",
            current_revision=1,
        )
        db.add(scene)
        db.flush()

    rev = SceneRevision(
        scene_id=scene.id,
        revision_number=next_rev,
        manifest_json=json.dumps(manifest, ensure_ascii=False),
    )
    db.add(rev)
    db.flush()

    for a in unique_assets.values():
        existing_a = (
            db.query(Asset)
            .filter(Asset.scene_id == scene.id, Asset.asset_path == a["path"])
            .one_or_none()
        )
        if existing_a is None:
            db.add(Asset(
                scene_id=scene.id,
                asset_path=a["path"],
                sha256=a["sha256"],
                size_bytes=a["size_bytes"],
                media_type=a["media_type"],
            ))
        else:
            existing_a.sha256 = a["sha256"]
            existing_a.size_bytes = a["size_bytes"]
        db.add(RevisionAsset(
            revision_id=rev.id,
            asset_path=a["path"],
            sha256=a["sha256"],
            size_bytes=a["size_bytes"],
            media_type=a["media_type"],
        ))

    db.commit()
    return {
        "ok": True,
        "scene_id": scene.id,
        "title": scene.title,
        "visibility": scene.visibility,
        "ground_type": manifest["ground_type"],
        "model_count": len(models_manifest),
        "revision_number": 1,
    }


def seed_builtin_forest_assets_and_scene() -> None:
    """Ensure DB helper tables exist and purge legacy builtin scenes so only user-managed scenes (e.g. islandtest) remain."""
    from ..database import SessionLocal

    db = SessionLocal()
    try:
        _ensure_asset_library_table(db)
        _ensure_scene_user_role_column(db)
        _ensure_bot_and_deletion_tables(db)
        _process_due_scene_deletions(db)
        # Remove legacy builtin scenes so only user-created scenes (islandtest) remain
        for legacy_id in ("scene_forest_glade_treegen", "scene_alpine_valley"):
            if db.query(Scene).filter(Scene.id == legacy_id).one_or_none() is not None:
                _hard_delete_scene(db, legacy_id)
        _seed_builtin_basic_scenes(db)
        db.commit()
    finally:
        db.close()


def _seed_builtin_basic_scenes(db: Session) -> None:
    """One-time idempotent seed of the 3 Basic Scenes (Ocean / Land / Desert) as real Scene rows.

    Uses `inrealm_seed_flags` so admin renames, capability edits, unpublishes, or deletions
    are respected across restarts.
    """
    from sqlalchemy import text

    db.execute(text(
        """
        CREATE TABLE IF NOT EXISTS inrealm_seed_flags (
            key VARCHAR(64) PRIMARY KEY,
            created_at VARCHAR(64) NOT NULL
        )
        """
    ))
    flag_key = "builtin_basic_scenes_v1"
    already = db.execute(
        text("SELECT key FROM inrealm_seed_flags WHERE key = :k"),
        {"k": flag_key},
    ).fetchone()
    if already is not None:
        return

    specs = [
        (
            "basic_ocean",
            "Ocean 海",
            "Basic Scene：含 Ocean 海水 & Glass Sea 玻璃海全部控制（波浪 / 泡沫 / 透明度 / 反射 / 色调 / 水位）。",
            "ocean",
            True,
            {"sky": True, "ocean": True, "lake": False, "river": False, "river_lake": False, "season": False, "wind": False, "foliage_scale": False, "weather_rain": True, "weather_snow": False},
        ),
        (
            "basic_land",
            "Land 陆地",
            "Basic Scene：含地形起伏 / 纹理颜色深浅 / 草地密度 / 高度 / 野花控制。",
            "land_only",
            False,
            {"sky": True, "ocean": False, "lake": False, "river": False, "river_lake": False, "season": True, "wind": False, "foliage_scale": False, "weather_rain": True, "weather_snow": True},
        ),
        (
            "basic_desert",
            "Desert 沙漠",
            "Basic Scene：含地形起伏 / 沙色（白 → 金黄）控制。",
            "desert",
            False,
            {"sky": True, "ocean": False, "lake": False, "river": False, "river_lake": False, "season": False, "wind": False, "foliage_scale": False, "weather_rain": True, "weather_snow": False},
        ),
    ]
    for sid, title, desc, gt, ocean_on, caps in specs:
        existing = db.query(Scene).filter(Scene.id == sid).one_or_none()
        if existing is not None:
            continue
        manifest = {
            "format": "inrealm-scene-pack",
            "formatVersion": 1,
            "tier": "basic",
            "builtin_basic": True,
            "scene": {"id": sid, "title": title},
            "ground_type": gt,
            "ocean_enabled": ocean_on,
            "capabilities": caps,
            "content": {"models": []},
        }
        scene = Scene(
            id=sid,
            owner_id="owner_builtin",
            title=title,
            description=desc,
            visibility="public",
            status="published",
            current_revision=1,
        )
        db.add(scene)
        db.flush()
        db.add(SceneRevision(
            scene_id=sid,
            revision_number=1,
            manifest_json=json.dumps(manifest, ensure_ascii=False),
        ))

    db.execute(
        text("INSERT INTO inrealm_seed_flags (key, created_at) VALUES (:k, :ts)"),
        {"k": flag_key, "ts": datetime.now(timezone.utc).isoformat()},
    )


class RegionStackFloorSpec(BaseModel):
    floor: int = Field(ge=1, le=200)
    z: float = Field(ge=0.0, le=4096.0)
    scene_id: str = Field(min_length=1, max_length=128)


class RegionStackDeployRequest(BaseModel):
    region_name: str = Field(min_length=1, max_length=128)
    center_x: float = Field(default=128.0, ge=0.0, le=256.0)
    center_y: float = Field(default=128.0, ge=0.0, le=256.0)
    first_floor_z: float = Field(default=200.0, ge=0.0, le=4096.0)
    step_z: float = Field(default=200.0, ge=30.0, le=2000.0)
    max_z: float = Field(default=3800.0, ge=30.0, le=4096.0)
    replace_existing: bool = True
    floors: list[RegionStackFloorSpec] = Field(default_factory=list)


@router.post("/owner/region-stack/deploy", status_code=status.HTTP_201_CREATED)
def owner_deploy_region_stack(
    body: RegionStackDeployRequest,
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """One-click deploy vertical multi-floor scenes across a single SL Region."""
    region_name = body.region_name.strip()
    if not body.floors:
        raise HTTPException(status_code=422, detail="At least one floor must be specified")

    # Resolve or auto-provision an owner gateway for stacked region bindings
    gw = (
        db.query(GatewayCredential)
        .filter(GatewayCredential.owner_id == owner_id, GatewayCredential.revoked.is_(False))
        .order_by(GatewayCredential.created_at.asc())
        .first()
    )
    if gw is None:
        gw_id = f"gw_stack_{hashlib.sha256(owner_id.encode('utf-8')).hexdigest()[:12]}"
        gw = db.query(GatewayCredential).filter(GatewayCredential.id == gw_id).one_or_none()
        if gw is None:
            gw = GatewayCredential(
                id=gw_id,
                owner_id=owner_id,
                token_hash=hash_token(f"owner-stack:{owner_id}:{new_opaque_id('gw_')}"),
                label="Owner Multi-Floor Stack Gateway",
                revoked=False,
            )
            db.add(gw)
            db.flush()

    if body.replace_existing:
        db.query(RegionBinding).filter(
            RegionBinding.region_name == region_name,
            RegionBinding.gateway_id == gw.id,
        ).delete(synchronize_session=False)

    scene_ids = {f.scene_id for f in body.floors}
    valid_scenes = {s.id for s in db.query(Scene).filter(Scene.id.in_(scene_ids)).all()}
    created_bindings: list[dict[str, Any]] = []
    for f in body.floors:
        if f.scene_id not in valid_scenes:
            raise HTTPException(status_code=404, detail=f"Scene '{f.scene_id}' not found")
        if f.z > body.max_z + 0.01:
            continue
        b = RegionBinding(
            gateway_id=gw.id,
            scene_id=f.scene_id,
            region_name=region_name,
            parcel_id=f"floor_{f.floor}",
            anchor_x=float(body.center_x),
            anchor_y=float(body.center_y),
            anchor_z=float(f.z),
            placement_mode="manual_anchor",
            elevation_mode="fixed_altitude",
            fixed_altitude_m=float(f.z),
            enabled=True,
        )
        db.add(b)
        db.flush()
        created_bindings.append({
            "binding_id": b.id,
            "floor": f.floor,
            "z": float(f.z),
            "scene_id": f.scene_id,
        })
    db.commit()
    return {
        "region_name": region_name,
        "center": [body.center_x, body.center_y],
        "deployed_count": len(created_bindings),
        "floors": created_bindings,
    }


@router.delete("/owner/region-stack/{region_name}")
def owner_clear_region_stack(
    region_name: str,
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Remove all stacked floor bindings for a given SL Region."""
    clean_region = region_name.strip()
    deleted = (
        db.query(RegionBinding)
        .filter(
            RegionBinding.region_name == clean_region,
            RegionBinding.parcel_id.like("floor_%"),
        )
        .delete(synchronize_session=False)
    )
    db.commit()
    return {"region_name": clean_region, "deleted_bindings": int(deleted or 0)}


@router.post("/owner/scene-users/{avatar_name}/purge-expired")
def owner_purge_expired_scene_user_assets(
    avatar_name: str,
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Purge private presets and uploaded GLB models for a user overdue >= 30 days (1 month)."""
    from sqlalchemy import text
    from ..models import Asset, AssetGrant, PreviewTicket, RezzerScenePreset, SceneDeployment

    _ensure_asset_library_table(db)
    norm = _normalize_avatar_name(avatar_name)
    owner_keys = _resolve_avatar_owner_keys(db, norm)
    deleted_models = 0
    deleted_presets = 0
    for ok in owner_keys:
        res = db.execute(text("DELETE FROM inrealm_asset_library WHERE owner_id = :o"), {"o": ok})
        deleted_models += res.rowcount or 0
    if owner_keys:
        priv_scenes = (
            db.query(Scene)
            .filter(Scene.owner_id.in_(owner_keys), Scene.visibility != "public")
            .all()
        )
        for s in priv_scenes:
            sid = s.id
            db.query(RezzerScenePreset).filter(RezzerScenePreset.inrealm_scene_id == sid).delete(synchronize_session=False)
            db.query(RegionBinding).filter(RegionBinding.scene_id == sid).delete(synchronize_session=False)
            db.query(SceneDeployment).filter(SceneDeployment.scene_id == sid).delete(synchronize_session=False)
            db.query(SceneAvatarGrant).filter(SceneAvatarGrant.scene_id == sid).delete(synchronize_session=False)
            db.query(PreviewTicket).filter(PreviewTicket.scene_id == sid).delete(synchronize_session=False)
            db.query(AssetGrant).filter(AssetGrant.scene_id == sid).delete(synchronize_session=False)
            rev_ids = [r[0] for r in db.query(SceneRevision.id).filter(SceneRevision.scene_id == sid).all()]
            if rev_ids:
                db.query(RevisionAsset).filter(RevisionAsset.revision_id.in_(rev_ids)).delete(synchronize_session=False)
            db.query(SceneRevision).filter(SceneRevision.scene_id == sid).delete(synchronize_session=False)
            db.query(Asset).filter(Asset.scene_id == sid).delete(synchronize_session=False)
            db.delete(s)
            deleted_presets += 1
    db.commit()
    return {
        "avatar_name": norm,
        "deleted_models": deleted_models,
        "deleted_presets": deleted_presets,
    }


def _ensure_bot_and_deletion_tables(db: Session) -> None:
    from sqlalchemy import text
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS inrealm_bot_notifications (
            id VARCHAR(64) PRIMARY KEY,
            avatar_uuid VARCHAR(64) NOT NULL DEFAULT '',
            avatar_name VARCHAR(128) NOT NULL DEFAULT '',
            message TEXT NOT NULL,
            category VARCHAR(64) NOT NULL DEFAULT 'scene_delete_notice',
            related_scene_id VARCHAR(64) NOT NULL DEFAULT '',
            status VARCHAR(32) NOT NULL DEFAULT 'pending',
            created_at VARCHAR(64) NOT NULL,
            sent_at VARCHAR(64)
        )
    """))
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS inrealm_scene_deletions (
            scene_id VARCHAR(64) PRIMARY KEY,
            scheduled_delete_at VARCHAR(64) NOT NULL,
            notified_count INTEGER NOT NULL DEFAULT 0,
            created_at VARCHAR(64) NOT NULL
        )
    """))
    db.commit()


def _cleanup_unreferenced_blobs_for_scene(db: Session, scene_id: str, candidate_digests: set[str]) -> None:
    from sqlalchemy import text
    from .. import storage
    from ..models import Asset

    try:
        storage.delete_scene_storage(scene_id)
    except Exception:
        pass

    for sha in candidate_digests:
        try:
            if db.query(Asset.id).filter(Asset.sha256 == sha).first() is not None:
                continue
            if db.query(RevisionAsset.id).filter(RevisionAsset.sha256 == sha).first() is not None:
                continue
            in_lib = False
            try:
                row = db.execute(
                    text("SELECT 1 FROM inrealm_asset_library WHERE sha256 = :sha LIMIT 1"),
                    {"sha": sha},
                ).fetchone()
                in_lib = row is not None
            except Exception:
                in_lib = False
            if not in_lib:
                storage.delete_blob(sha)
        except Exception:
            pass


def _hard_delete_scene(db: Session, scene_id: str) -> None:
    from sqlalchemy import text
    from ..models import Asset, AssetGrant, PreviewTicket, RezzerScenePreset, SceneDeployment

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
    try:
        db.execute(text("DELETE FROM inrealm_scene_deletions WHERE scene_id = :sid"), {"sid": scene_id})
    except Exception:
        pass
    scene = db.query(Scene).filter(Scene.id == scene_id).one_or_none()
    if scene is not None:
        db.delete(scene)
    db.flush()
    _cleanup_unreferenced_blobs_for_scene(db, scene_id, candidate_digests)


def _process_due_scene_deletions(db: Session) -> list[str]:
    from sqlalchemy import text
    _ensure_bot_and_deletion_tables(db)
    now_iso = datetime.now(timezone.utc).isoformat()
    due_rows = db.execute(
        text("SELECT scene_id FROM inrealm_scene_deletions WHERE scheduled_delete_at <= :now"),
        {"now": now_iso},
    ).fetchall()
    deleted_ids: list[str] = []
    for r in due_rows:
        sid = r[0]
        _hard_delete_scene(db, sid)
        deleted_ids.append(sid)
    if deleted_ids:
        db.commit()
    return deleted_ids


class SafeDeleteSceneRequest(BaseModel):
    mode: str = Field(default="immediate", pattern="^(immediate|replace|notify_5d)$")
    replacement_scene_id: str = Field(default="", max_length=128)
    custom_message: str = Field(default="", max_length=500)


class UpdateSceneCapabilitiesRequest(BaseModel):
    sky: bool = True
    ocean: bool = False
    lake: bool = False
    river: bool = False
    river_lake: bool = False
    season: bool = False
    wind: bool = False
    foliage_scale: bool = False
    weather_rain: bool = True
    weather_snow: bool = True
    env_foliage_scale: float | None = Field(default=None, ge=0.4, le=2.5)
    env_glb_wind: float | None = Field(default=None, ge=0.0, le=3.0)


@router.patch("/owner/scenes/{scene_id}/capabilities")
def owner_update_scene_capabilities(
    scene_id: str,
    body: UpdateSceneCapabilitiesRequest,
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Update a scene's capabilities flags (sky, ocean, lake, river, season, wind, foliage_scale) on its active revision."""
    scene = db.query(Scene).filter(Scene.id == scene_id).one_or_none()
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")
    rev = (
        db.query(SceneRevision)
        .filter(
            SceneRevision.scene_id == scene.id,
            SceneRevision.revision_number == scene.current_revision,
        )
        .one_or_none()
    )
    has_lake = bool(body.lake or (body.river_lake and not body.river))
    has_river = bool(body.river)
    caps = {
        "sky": bool(body.sky),
        "ocean": bool(body.ocean),
        "lake": has_lake,
        "river": has_river,
        "river_lake": bool(has_lake or has_river),
        "season": bool(body.season),
        "wind": bool(body.wind),
        "foliage_scale": bool(body.foliage_scale),
        "weather_rain": bool(body.weather_rain),
        "weather_snow": bool(body.weather_snow),
    }
    if rev is None:
        manifest = {
            "format": "inrealm-scene-pack",
            "formatVersion": 1,
            "scene": {"id": scene.id, "title": scene.title},
            "ground_type": "ocean" if caps["ocean"] else "land_only",
            "ocean_enabled": caps["ocean"],
            "capabilities": caps,
            "content": {"models": []},
        }
        scene.current_revision = max(1, int(scene.current_revision or 1))
        rev = SceneRevision(
            scene_id=scene.id,
            revision_number=scene.current_revision,
            manifest_json=json.dumps(manifest, ensure_ascii=False),
        )
        db.add(rev)
    else:
        try:
            manifest = json.loads(rev.manifest_json or "{}")
        except Exception:
            manifest = {}
        manifest["capabilities"] = caps
        manifest["ocean_enabled"] = caps["ocean"]
        if body.env_foliage_scale is not None or body.env_glb_wind is not None:
            es = manifest.get("env_settings") if isinstance(manifest.get("env_settings"), dict) else {}
            if body.env_foliage_scale is not None:
                es["foliage_scale"] = round(float(body.env_foliage_scale), 3)
            if body.env_glb_wind is not None:
                es["glb_wind"] = round(float(body.env_glb_wind), 3)
            manifest["env_settings"] = es
        if not caps["ocean"] and manifest.get("ground_type") == "ocean":
            manifest["ground_type"] = "land_only"
        elif caps["ocean"] and manifest.get("ground_type") == "land_only":
            manifest["ground_type"] = "ocean"
        rev.manifest_json = json.dumps(manifest, ensure_ascii=False)
    scene.updated_at = datetime.now(timezone.utc)
    db.commit()
    return {"ok": True, "scene_id": scene.id, "capabilities": caps}


class CloneToImagoRequest(BaseModel):
    title: str | None = None


class SyncImagoRequest(BaseModel):
    direction: str = Field(pattern="^(viewer_to_web|web_to_viewer)$")
    target_scene_id: str | None = None


def _copy_revision_assets(db: Session, src_rev: SceneRevision | None, dst_rev: SceneRevision) -> int:
    from ..models import RevisionAsset

    if src_rev is None:
        return 0
    src_assets = db.query(RevisionAsset).filter(RevisionAsset.revision_id == src_rev.id).all()
    count = 0
    for ra in src_assets:
        db.add(
            RevisionAsset(
                revision_id=dst_rev.id,
                asset_path=ra.asset_path,
                sha256=ra.sha256,
                size_bytes=ra.size_bytes,
                media_type=ra.media_type,
            )
        )
        count += 1
    return count


@router.post("/owner/scenes/{scene_id}/clone-to-imago")
def owner_clone_scene_to_imago(
    scene_id: str,
    body: CloneToImagoRequest | None = None,
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Create a standalone Imago Web scene copy from a Viewer scene, linked for bidirectional sync."""
    from ..security import new_opaque_id

    src_scene = db.query(Scene).filter(Scene.id == scene_id).one_or_none()
    if src_scene is None:
        raise HTTPException(status_code=404, detail="Source scene not found")

    src_rev = (
        db.query(SceneRevision)
        .filter(
            SceneRevision.scene_id == src_scene.id,
            SceneRevision.revision_number == src_scene.current_revision,
        )
        .one_or_none()
    )
    try:
        src_manifest = json.loads((src_rev.manifest_json if src_rev else None) or "{}")
    except Exception:
        src_manifest = {}

    if src_manifest.get("imago_standalone"):
        raise HTTPException(status_code=400, detail="This scene is already an Imago standalone scene.")

    existing_linked_id = str(src_manifest.get("linked_imago_scene_id") or "").strip()
    if existing_linked_id:
        existing_imago = db.query(Scene).filter(Scene.id == existing_linked_id).one_or_none()
        if existing_imago is not None:
            return {
                "ok": True,
                "already_exists": True,
                "viewer_scene_id": src_scene.id,
                "imago_scene_id": existing_imago.id,
                "title": existing_imago.title,
                "imago_url": f"https://inrealm.cc/?world=inrealm:{existing_imago.id}",
            }

    new_id = new_opaque_id("scene")
    new_title = ((body.title if body else None) or src_scene.title or "Untitled Scene").strip()
    imago_manifest = json.loads(json.dumps(src_manifest))
    imago_manifest["imago_standalone"] = True
    imago_manifest["source_viewer_scene_id"] = src_scene.id
    imago_manifest.pop("linked_imago_scene_id", None)
    if isinstance(imago_manifest.get("scene"), dict):
        imago_manifest["scene"]["id"] = new_id
        imago_manifest["scene"]["title"] = new_title

    now = datetime.now(timezone.utc)
    imago_scene = Scene(
        id=new_id,
        owner_id=owner_id,
        title=new_title,
        description=src_scene.description or f"Imago standalone copy of {src_scene.title}",
        visibility="public",
        status="published",
        current_revision=1,
        source_scene_id=src_scene.id,
    )
    db.add(imago_scene)
    db.flush()

    imago_rev = SceneRevision(
        scene_id=imago_scene.id,
        revision_number=1,
        manifest_json=json.dumps(imago_manifest, ensure_ascii=False),
    )
    db.add(imago_rev)
    db.flush()
    copied_assets = _copy_revision_assets(db, src_rev, imago_rev)

    # Link source Viewer scene to the new Imago copy
    src_manifest["linked_imago_scene_id"] = imago_scene.id
    if src_rev is None:
        src_scene.current_revision = max(1, int(src_scene.current_revision or 1))
        src_rev = SceneRevision(
            scene_id=src_scene.id,
            revision_number=src_scene.current_revision,
            manifest_json=json.dumps(src_manifest, ensure_ascii=False),
        )
        db.add(src_rev)
    else:
        src_rev.manifest_json = json.dumps(src_manifest, ensure_ascii=False)
    src_scene.updated_at = now
    db.commit()

    return {
        "ok": True,
        "already_exists": False,
        "viewer_scene_id": src_scene.id,
        "imago_scene_id": imago_scene.id,
        "title": imago_scene.title,
        "copied_assets": copied_assets,
        "imago_url": f"https://inrealm.cc/?world=inrealm:{imago_scene.id}",
    }


@router.post("/owner/scenes/{scene_id}/sync-imago")
def owner_sync_scene_imago(
    scene_id: str,
    body: SyncImagoRequest,
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Bidirectional sync between a Viewer scene and its standalone Imago Web copy."""
    scene = db.query(Scene).filter(Scene.id == scene_id).one_or_none()
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")

    rev = (
        db.query(SceneRevision)
        .filter(
            SceneRevision.scene_id == scene.id,
            SceneRevision.revision_number == scene.current_revision,
        )
        .one_or_none()
    )
    try:
        manifest = json.loads((rev.manifest_json if rev else None) or "{}")
    except Exception:
        manifest = {}

    is_imago = bool(manifest.get("imago_standalone", False))
    if is_imago:
        imago_scene = scene
        viewer_id = (body.target_scene_id or manifest.get("source_viewer_scene_id") or scene.source_scene_id or "").strip()
        viewer_scene = db.query(Scene).filter(Scene.id == viewer_id).one_or_none() if viewer_id else None
    else:
        viewer_scene = scene
        imago_id = (body.target_scene_id or manifest.get("linked_imago_scene_id") or "").strip()
        imago_scene = db.query(Scene).filter(Scene.id == imago_id).one_or_none() if imago_id else None

    if viewer_scene is None or imago_scene is None:
        raise HTTPException(status_code=404, detail="Paired Viewer/Imago scene not found. Please create Imago copy first.")

    src_scene, dst_scene = (
        (viewer_scene, imago_scene)
        if body.direction == "viewer_to_web"
        else (imago_scene, viewer_scene)
    )
    src_rev = (
        db.query(SceneRevision)
        .filter(
            SceneRevision.scene_id == src_scene.id,
            SceneRevision.revision_number == src_scene.current_revision,
        )
        .one_or_none()
    )
    try:
        src_manifest = json.loads((src_rev.manifest_json if src_rev else None) or "{}")
    except Exception:
        src_manifest = {}

    dst_manifest = json.loads(json.dumps(src_manifest))
    if body.direction == "viewer_to_web":
        dst_manifest["imago_standalone"] = True
        dst_manifest["source_viewer_scene_id"] = viewer_scene.id
        dst_manifest.pop("linked_imago_scene_id", None)
    else:
        dst_manifest["imago_standalone"] = False
        dst_manifest["linked_imago_scene_id"] = imago_scene.id
        dst_manifest.pop("source_viewer_scene_id", None)

    if isinstance(dst_manifest.get("scene"), dict):
        dst_manifest["scene"]["id"] = dst_scene.id
        dst_manifest["scene"]["title"] = dst_scene.title

    next_rev_num = max(1, int(dst_scene.current_revision or 0) + 1)
    dst_rev = SceneRevision(
        scene_id=dst_scene.id,
        revision_number=next_rev_num,
        manifest_json=json.dumps(dst_manifest, ensure_ascii=False),
    )
    db.add(dst_rev)
    db.flush()
    copied_assets = _copy_revision_assets(db, src_rev, dst_rev)

    dst_scene.current_revision = next_rev_num
    dst_scene.updated_at = datetime.now(timezone.utc)
    if body.direction == "viewer_to_web":
        dst_scene.status = "published"
        dst_scene.visibility = "public"
    db.commit()

    return {
        "ok": True,
        "direction": body.direction,
        "viewer_scene_id": viewer_scene.id,
        "imago_scene_id": imago_scene.id,
        "target_scene_id": dst_scene.id,
        "new_revision": next_rev_num,
        "copied_assets": copied_assets,
        "imago_url": f"https://inrealm.cc/?world=inrealm:{imago_scene.id}",
    }


@router.get("/owner/scenes/{scene_id}/export-zip")
def owner_export_scene_zip(
    scene_id: str,
    revision_number: int | None = None,
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> Response:
    """Export any scene's revision manifest.json + all GLB/assets as a standard .zip archive."""
    import io
    import re
    import zipfile
    from urllib.parse import quote
    from ..models import RevisionAsset

    scene = db.query(Scene).filter(Scene.id == scene_id).one_or_none()
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")

    target_rev = revision_number if revision_number is not None else max(1, int(scene.current_revision or 1))
    rev = (
        db.query(SceneRevision)
        .filter(
            SceneRevision.scene_id == scene.id,
            SceneRevision.revision_number == target_rev,
        )
        .one_or_none()
    )
    if rev is None:
        raise HTTPException(status_code=404, detail="Scene revision not found")

    try:
        manifest = json.loads(rev.manifest_json or "{}")
    except Exception:
        manifest = {}

    assets = db.query(RevisionAsset).filter(RevisionAsset.revision_id == rev.id).all()

    # Build set of referenced GLB paths from manifest.content.models so deleted models are omitted from ZIP
    referenced_glbs: set[str] | None = None
    if isinstance(manifest.get("content"), dict) and isinstance(manifest["content"].get("models"), list):
        referenced_glbs = set()
        for m in manifest["content"]["models"]:
            if isinstance(m, dict):
                ap = str(m.get("asset") or m.get("path") or "").lstrip("/").replace("\\", "/")
                if ap:
                    referenced_glbs.add(ap)

    import os
    import tempfile
    from starlette.background import BackgroundTask
    from starlette.responses import FileResponse, JSONResponse

    tmp_fd, tmp_path = tempfile.mkstemp(prefix="inrealm_export_", suffix=".zip")
    os.close(tmp_fd)
    seen_paths: set[str] = set()
    skipped_assets: list[str] = []
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
            manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            zf.writestr("manifest.json", manifest_bytes)
            for ra in assets:
                rel_path = (ra.asset_path or "").lstrip("/").replace("\\", "/")
                if not rel_path or ".." in rel_path.split("/") or rel_path in seen_paths:
                    continue
                if referenced_glbs is not None and rel_path.lower().endswith(".glb") and rel_path not in referenced_glbs:
                    continue
                try:
                    data = storage.get_bytes(ra.sha256)
                except Exception:
                    skipped_assets.append(rel_path)
                    continue
                if data is None:
                    skipped_assets.append(rel_path)
                    continue
                seen_paths.add(rel_path)
                lower_p = rel_path.lower()
                compress = (
                    zipfile.ZIP_STORED
                    if lower_p.endswith((".glb", ".png", ".jpg", ".jpeg", ".webp", ".ktx2"))
                    else zipfile.ZIP_DEFLATED
                )
                zf.writestr(rel_path, data, compress_type=compress)
                del data
    except Exception as exc:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return JSONResponse(
            status_code=500,
            content={"detail": f"export-zip failed: {type(exc).__name__}: {exc}"},
        )

    if skipped_assets:
        import logging
        logging.getLogger(__name__).warning(
            "export-zip scene=%s rev=%s skipped %d missing/unreadable assets",
            scene.id, target_rev, len(skipped_assets),
        )

    safe_ascii = re.sub(r"[^A-Za-z0-9._-]+", "_", (scene.title or scene.id)).strip("_") or scene.id
    ascii_name = f"{safe_ascii}-rev{target_rev}.zip"
    utf8_name = quote(f"{(scene.title or scene.id).strip()}-rev{target_rev}.zip")

    def _cleanup_tmp(path: str) -> None:
        try:
            os.unlink(path)
        except OSError:
            pass

    return FileResponse(
        path=tmp_path,
        media_type="application/zip",
        filename=ascii_name,
        background=BackgroundTask(_cleanup_tmp, tmp_path),
        headers={
            "Content-Disposition": f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{utf8_name}',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Export-Skipped": str(len(skipped_assets)),
        },
    )


@router.post("/owner/scenes/{scene_id}/replace-zip")
async def owner_replace_scene_zip(
    scene_id: str,
    file: UploadFile = File(...),
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Replace an existing scene in-place from an uploaded ZIP bundle (keeps scene_id, bindings, and Imago link; rev + 1)."""
    import io
    import mimetypes
    import zipfile
    from ..models import RevisionAsset

    scene = db.query(Scene).filter(Scene.id == scene_id).one_or_none()
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")

    archive_bytes = await file.read()
    if not archive_bytes:
        raise HTTPException(status_code=422, detail="Uploaded ZIP file is empty")

    try:
        zf = zipfile.ZipFile(io.BytesIO(archive_bytes), "r")
    except zipfile.BadZipFile as exc:
        raise HTTPException(status_code=422, detail="Uploaded file is not a valid ZIP archive") from exc

    entries: dict[str, bytes] = {}
    with zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            raw_name = (info.filename or "").replace("\\", "/").lstrip("/")
            parts = [p for p in raw_name.split("/") if p and p != "."]
            if not parts or ".." in parts or parts[0] == "__MACOSX":
                continue
            entries["/".join(parts)] = zf.read(info)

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
        new_manifest = json.loads(entries[manifest_key].decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Invalid manifest.json: {exc}") from exc

    if not isinstance(new_manifest, dict):
        raise HTTPException(status_code=422, detail="manifest.json must be a JSON object")

    # Preserve existing Imago linkage / standalone flags from current active revision
    prev_rev = (
        db.query(SceneRevision)
        .filter(
            SceneRevision.scene_id == scene.id,
            SceneRevision.revision_number == scene.current_revision,
        )
        .one_or_none()
    )
    try:
        prev_manifest = json.loads((prev_rev.manifest_json if prev_rev else None) or "{}")
    except Exception:
        prev_manifest = {}

    if prev_manifest.get("imago_standalone"):
        new_manifest["imago_standalone"] = True
        if prev_manifest.get("source_viewer_scene_id"):
            new_manifest["source_viewer_scene_id"] = prev_manifest["source_viewer_scene_id"]
        new_manifest.pop("linked_imago_scene_id", None)
    else:
        new_manifest.pop("imago_standalone", None)
        if prev_manifest.get("linked_imago_scene_id"):
            new_manifest["linked_imago_scene_id"] = prev_manifest["linked_imago_scene_id"]
        new_manifest.pop("source_viewer_scene_id", None)

    # Always preserve saved scene placement / root / anchor / yaw & tuned env settings
    # so in-place ZIP replacement stays at the exact same world position & orientation.
    for pos_key in ("placement", "root", "root_point", "anchor", "anchor_position", "world_yaw_deg", "world_yaw_rad"):
        if pos_key in prev_manifest and prev_manifest[pos_key] is not None:
            new_manifest[pos_key] = prev_manifest[pos_key]
    if "placement" not in new_manifest:
        # Backfill placement from existing RegionBinding (active preferred, then latest historical)
        active_b = (
            db.query(RegionBinding)
            .filter(RegionBinding.scene_id == scene.id)
            .order_by(RegionBinding.enabled.desc(), RegionBinding.updated_at.desc())
            .first()
        )
        if active_b is not None:
            bx = float(active_b.anchor_x or 0.0)
            by = float(active_b.anchor_y or 0.0)
            bz = float(active_b.fixed_altitude_m if active_b.fixed_altitude_m is not None else (active_b.anchor_z or 0.0))
            byaw = float(active_b.rotation_yaw_deg or 0.0)
            if any(abs(v) > 1e-6 for v in (bx, by, bz, byaw)):
                new_manifest["placement"] = {
                    "anchor_x": bx,
                    "anchor_y": by,
                    "anchor_z": bz,
                    "rotation_yaw_deg": byaw,
                }
    if "env_settings" in prev_manifest and isinstance(prev_manifest["env_settings"], dict):
        new_manifest["env_settings"] = prev_manifest["env_settings"]
    if "capabilities" in prev_manifest and isinstance(prev_manifest["capabilities"], dict):
        new_manifest["capabilities"] = prev_manifest["capabilities"]
    if "audio_stream_url" in prev_manifest and prev_manifest["audio_stream_url"]:
        new_manifest["audio_stream_url"] = prev_manifest["audio_stream_url"]

    if isinstance(new_manifest.get("scene"), dict):
        new_manifest["scene"]["id"] = scene.id
        new_manifest["scene"]["title"] = scene.title
    new_manifest["sceneId"] = scene.id
    new_manifest["name"] = scene.title

    skip_names = {"manifest.json", "assets.json", "readme_import.txt", "readme.txt", "readme.md"}
    asset_files: list[tuple[str, bytes]] = []
    for full_rel in sorted(entries.keys()):
        if prefix and not full_rel.startswith(prefix):
            continue
        rel = full_rel[len(prefix):] if prefix else full_rel
        if not rel or rel.lower() in skip_names:
            continue
        asset_files.append((rel, entries[full_rel]))

    next_rev_num = max(1, int(scene.current_revision or 0) + 1)
    new_rev = SceneRevision(
        scene_id=scene.id,
        revision_number=next_rev_num,
        manifest_json=json.dumps(new_manifest, ensure_ascii=False),
    )
    db.add(new_rev)
    db.flush()

    for rel_path, data in asset_files:
        digest = storage.put_bytes(data)
        guessed, _ = mimetypes.guess_type(rel_path)
        if rel_path.lower().endswith(".glb"):
            media_type = "model/gltf-binary"
        elif rel_path.lower().endswith(".gltf"):
            media_type = "model/gltf+json"
        elif rel_path.lower().endswith(".json"):
            media_type = "application/json"
        elif rel_path.lower().endswith(".png"):
            media_type = "image/png"
        else:
            media_type = guessed or "application/octet-stream"
        db.add(
            RevisionAsset(
                revision_id=new_rev.id,
                asset_path=rel_path,
                sha256=digest,
                size_bytes=len(data),
                media_type=media_type,
            )
        )

    scene.current_revision = next_rev_num
    scene.updated_at = datetime.now(timezone.utc)
    db.commit()

    model_count = len(((new_manifest.get("content") or {}).get("models")) or [])
    return {
        "ok": True,
        "scene_id": scene.id,
        "title": scene.title,
        "new_revision": next_rev_num,
        "asset_count": len(asset_files),
        "model_count": model_count,
    }


@router.get("/owner/scenes/{scene_id}/usage")
def owner_get_scene_usage(
    scene_id: str,
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Check active parcel bindings & affected SL users before deleting a scene."""
    from sqlalchemy import text

    _process_due_scene_deletions(db)
    scene = db.query(Scene).filter(Scene.id == scene_id).one_or_none()
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")
    bindings = (
        db.query(RegionBinding)
        .filter(RegionBinding.scene_id == scene_id, RegionBinding.enabled.is_(True))
        .all()
    )
    gw_ids = {b.gateway_id for b in bindings if b.gateway_id}
    gw_map: dict[str, GatewayCredential] = {}
    if gw_ids:
        for gw in db.query(GatewayCredential).filter(GatewayCredential.id.in_(gw_ids)).all():
            gw_map[gw.id] = gw
    affected_users: list[dict[str, str]] = []
    seen_users: set[str] = set()
    for b in bindings:
        gw = gw_map.get(b.gateway_id)
        if gw is None:
            continue
        oid = (gw.owner_id or "").strip()
        av_uuid = oid[len("avatar:"):] if oid.startswith("avatar:") else ""
        av_name = (gw.label or "").strip()
        if av_name.lower().startswith("avatar:"):
            av_name = av_name[len("avatar:"):].strip()
        key = av_uuid or av_name or gw.id
        if key not in seen_users:
            seen_users.add(key)
            affected_users.append({
                "avatar_uuid": av_uuid,
                "avatar_name": av_name or gw.id,
                "region_name": b.region_name or "",
                "parcel_id": b.parcel_id or "",
            })
    sched = db.execute(
        text("SELECT scheduled_delete_at, notified_count FROM inrealm_scene_deletions WHERE scene_id = :sid"),
        {"sid": scene_id},
    ).fetchone()
    return {
        "scene_id": scene.id,
        "title": scene.title,
        "status": scene.status,
        "active_binding_count": len(bindings),
        "affected_users": affected_users,
        "scheduled_delete_at": sched[0] if sched else None,
        "notified_count": int(sched[1]) if sched else 0,
    }


@router.post("/owner/scenes/{scene_id}/safe-delete")
def owner_safe_delete_scene(
    scene_id: str,
    body: SafeDeleteSceneRequest,
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Delete a scene immediately, replace it across active parcels first, or notify users and delete in 5 days."""
    from sqlalchemy import text

    _ensure_bot_and_deletion_tables(db)
    scene = db.query(Scene).filter(Scene.id == scene_id).one_or_none()
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")

    if body.mode == "replace":
        rep_id = body.replacement_scene_id.strip()
        if not rep_id or rep_id == scene_id:
            raise HTTPException(status_code=422, detail="请选择一个有效的替换目标场景")
        rep_scene = db.query(Scene).filter(Scene.id == rep_id).one_or_none()
        if rep_scene is None:
            raise HTTPException(status_code=404, detail="替换目标场景不存在")
        replaced = (
            db.query(RegionBinding)
            .filter(RegionBinding.scene_id == scene_id)
            .update({RegionBinding.scene_id: rep_id}, synchronize_session=False)
        )
        _hard_delete_scene(db, scene_id)
        db.commit()
        return {
            "action": "replaced_and_deleted",
            "deleted_scene_id": scene_id,
            "replacement_scene_id": rep_id,
            "replacement_title": rep_scene.title,
            "rebound_count": int(replaced or 0),
        }

    if body.mode == "notify_5d":
        usage = owner_get_scene_usage(scene_id, owner_id=owner_id, db=db)
        now = datetime.now(timezone.utc)
        delete_at = (now + timedelta(days=5)).isoformat()
        now_iso = now.isoformat()
        msg_text = body.custom_message.strip() or (
            f"【InRealm 通知】您地块正在使用的场景「{scene.title}」将于 5 天内下线删除，"
            "请在 5 天内打开 InRealm Controls 更换其他场景。"
        )
        notified = 0
        for u in usage["affected_users"]:
            if not u.get("avatar_uuid") and not u.get("avatar_name"):
                continue
            nid = new_opaque_id("notif_")
            db.execute(
                text(
                    "INSERT INTO inrealm_bot_notifications "
                    "(id, avatar_uuid, avatar_name, message, category, related_scene_id, status, created_at) "
                    "VALUES (:id, :au, :an, :msg, 'scene_delete_notice', :sid, 'pending', :ts)"
                ),
                {
                    "id": nid,
                    "au": u.get("avatar_uuid") or "",
                    "an": u.get("avatar_name") or "",
                    "msg": msg_text,
                    "sid": scene_id,
                    "ts": now_iso,
                },
            )
            notified += 1
        scene.status = "pending_delete"
        db.execute(
            text("DELETE FROM inrealm_scene_deletions WHERE scene_id = :sid"),
            {"sid": scene_id},
        )
        db.execute(
            text(
                "INSERT INTO inrealm_scene_deletions (scene_id, scheduled_delete_at, notified_count, created_at) "
                "VALUES (:sid, :dt, :cnt, :ts)"
            ),
            {"sid": scene_id, "dt": delete_at, "cnt": notified, "ts": now_iso},
        )
        db.commit()
        return {
            "action": "scheduled_5d_delete",
            "scene_id": scene_id,
            "scheduled_delete_at": delete_at,
            "notified_count": notified,
            "message": msg_text,
        }

    # mode == "immediate"
    _hard_delete_scene(db, scene_id)
    db.commit()
    return {"action": "deleted_immediately", "scene_id": scene_id}


def _require_bot_or_owner(
    x_inrealm_bot_key: str | None = Header(default=None, alias="X-InRealm-Bot-Key"),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> str:
    bot_secret = os.getenv("INREALM_BOT_API_KEY", "").strip()
    owner_secret = os.getenv("INREALM_OWNER_API_KEY", "").strip()
    candidate = (x_inrealm_bot_key or x_api_key or "").strip()
    if bot_secret and hmac.compare_digest(candidate, bot_secret):
        return "bot"
    if owner_secret and hmac.compare_digest(candidate, owner_secret):
        return "owner"
    raise HTTPException(status_code=401, detail="Invalid bot or owner API key")


@router.get("/bot/pending-notifications")
def bot_list_pending_notifications(
    limit: int = 20,
    _caller: str = Depends(_require_bot_or_owner),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Poll endpoint for the always-online SL LSL Notifier Prim or SL Bot."""
    from sqlalchemy import text

    _process_due_scene_deletions(db)
    safe_limit = max(1, min(int(limit), 50))
    rows = db.execute(
        text(
            "SELECT id, avatar_uuid, avatar_name, message, category, related_scene_id, created_at "
            "FROM inrealm_bot_notifications WHERE status = 'pending' ORDER BY created_at ASC LIMIT :lim"
        ),
        {"lim": safe_limit},
    ).fetchall()
    return {
        "notifications": [
            {
                "id": r[0],
                "avatar_uuid": r[1],
                "avatar_name": r[2],
                "message": r[3],
                "category": r[4],
                "related_scene_id": r[5],
                "created_at": r[6],
            }
            for r in rows
        ]
    }


@router.post("/bot/notifications/{notif_id}/ack")
def bot_ack_notification(
    notif_id: str,
    _caller: str = Depends(_require_bot_or_owner),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Mark a queued SL IM notification as sent by the online Bot / LSL Notifier."""
    from sqlalchemy import text

    _ensure_bot_and_deletion_tables(db)
    now_iso = datetime.now(timezone.utc).isoformat()
    res = db.execute(
        text("UPDATE inrealm_bot_notifications SET status = 'sent', sent_at = :ts WHERE id = :id"),
        {"ts": now_iso, "id": notif_id},
    )
    db.commit()
    if (res.rowcount or 0) == 0:
        raise HTTPException(status_code=404, detail="Notification not found")
    return {"ok": True, "id": notif_id, "status": "sent"}


def _build_public_scene_payload(db: Session, s: Scene, base_url: str) -> dict[str, Any]:
    from urllib.parse import quote
    rev = (
        db.query(SceneRevision)
        .filter(SceneRevision.scene_id == s.id, SceneRevision.revision_number == s.current_revision)
        .one_or_none()
    )
    manifest: dict[str, Any] = {}
    if rev is not None:
        try:
            manifest = json.loads(rev.manifest_json or "{}")
        except Exception:
            manifest = {}
    gt = str(manifest.get("ground_type") or "ocean")
    raw_caps = manifest.get("capabilities") if isinstance(manifest.get("capabilities"), dict) else None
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
        caps = {
            "sky": True,
            "ocean": bool(manifest.get("ocean_enabled", gt != "land_only")),
            "lake": False,
            "river": False,
            "river_lake": False,
            "season": False,
            "wind": False,
            "foliage_scale": False,
        "weather_rain": True,
        "weather_snow": True,
            "weather_rain": True,
            "weather_snow": True,
        }
    assets_out: list[dict[str, Any]] = []
    if rev is not None:
        for ra in db.query(RevisionAsset).filter(RevisionAsset.revision_id == rev.id).all():
            assets_out.append({
                "path": ra.asset_path,
                "sha256": ra.sha256,
                "size_bytes": int(ra.size_bytes or 0),
                "media_type": ra.media_type or "model/gltf-binary",
                "url": f"{base_url}/api/v1/inrealm/public/scenes/{quote(s.id)}/asset?path={quote(ra.asset_path)}",
            })
    creator_name = "InRealm"
    oid = (s.owner_id or "").strip()
    if oid.startswith("avatar:"):
        desc = (s.description or "").strip()
        for marker in ("saved by ", "updated by "):
            idx = desc.lower().find(marker)
            if idx >= 0:
                creator_name = desc[idx + len(marker):].strip() or creator_name
                break
    return {
        "scene_id": s.id,
        "title": s.title,
        "description": s.description or "",
        "creator_name": creator_name,
        "current_revision": s.current_revision,
        "ground_type": gt,
        "capabilities": caps,
        "model_count": len(((manifest.get("content") or {}).get("models")) or []),
        "manifest": manifest,
        "assets": assets_out,
        "updated_at": s.updated_at.isoformat() if s.updated_at else None,
    }


def _public_base_url(request: Request) -> str:
    base_url = str(request.base_url).rstrip("/")
    if base_url.startswith("http://") and "localhost" not in base_url and "127.0.0.1" not in base_url:
        base_url = "https://" + base_url[len("http://"):]
    return base_url


@router.get("/public/scenes")
def list_public_inrealm_scenes(
    request: Request,
    include_basic: bool = False,
    db: Session = Depends(get_db),
) -> Response:
    """Public read-only catalog of published InRealm Public Scenes for automatic sync to inrealm.cc (Imago Web)."""
    from fastapi.responses import JSONResponse

    base_url = _public_base_url(request)
    rows = (
        db.query(Scene)
        .filter(Scene.visibility == "public", Scene.status == "published")
        .order_by(Scene.updated_at.desc())
        .all()
    )
    existing_ids = {s.id for s in rows}
    payloads = []
    for s in rows:
        p = _build_public_scene_payload(db, s, base_url)
        m = p.get("manifest") if isinstance(p.get("manifest"), dict) else {}
        tier, _ = _scene_tier_and_price(s, m)
        if not include_basic and tier == "basic":
            continue
        linked_imago = str(m.get("linked_imago_scene_id") or "").strip()
        # Avoid showing duplicate entries when a Viewer scene already has a standalone Imago copy
        if not m.get("imago_standalone") and linked_imago and linked_imago in existing_ids:
            continue
        payloads.append(p)
    return JSONResponse(
        content={"scenes": payloads},
        headers={
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "no-cache",
        },
    )


@router.get("/public/scenes/{scene_id}")
def get_public_inrealm_scene(
    scene_id: str,
    request: Request,
    db: Session = Depends(get_db),
) -> Response:
    """Fetch one published InRealm Public Scene manifest and public GLB asset URLs for inrealm.cc."""
    from fastapi.responses import JSONResponse

    s = (
        db.query(Scene)
        .filter(Scene.id == scene_id, Scene.visibility == "public", Scene.status == "published")
        .one_or_none()
    )
    if s is None:
        raise HTTPException(status_code=404, detail="Public scene not found")
    base_url = _public_base_url(request)
    return JSONResponse(
        content=_build_public_scene_payload(db, s, base_url),
        headers={
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "no-cache",
        },
    )


@router.get("/public/scenes/{scene_id}/asset")
def download_public_inrealm_scene_asset(
    scene_id: str,
    path: str,
    db: Session = Depends(get_db),
) -> Response:
    """Serve a GLB asset belonging to a published Public Scene with CORS for Three.js / inrealm.cc."""
    s = (
        db.query(Scene)
        .filter(Scene.id == scene_id, Scene.visibility == "public", Scene.status == "published")
        .one_or_none()
    )
    if s is None:
        raise HTTPException(status_code=404, detail="Public scene not found")
    rev = (
        db.query(SceneRevision)
        .filter(SceneRevision.scene_id == s.id, SceneRevision.revision_number == s.current_revision)
        .one_or_none()
    )
    if rev is None:
        raise HTTPException(status_code=404, detail="Revision not found")
    ra = (
        db.query(RevisionAsset)
        .filter(RevisionAsset.revision_id == rev.id, RevisionAsset.asset_path == path)
        .one_or_none()
    )
    if ra is None:
        raise HTTPException(status_code=404, detail="Asset not found in public scene")
    data = storage.get_bytes(ra.sha256)
    if data is None:
        raise HTTPException(status_code=404, detail="Asset blob missing from storage")
    return Response(
        content=data,
        media_type=ra.media_type or "model/gltf-binary",
        headers={
            "Cache-Control": "public, max-age=86400",
            "Access-Control-Allow-Origin": "*",
        },
    )


@router.delete("/scenes/{scene_id}")
def delete_private_scene_for_avatar(
    scene_id: str,
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Delete (archive + unbind) a private scene owned/granted to the requesting SL avatar."""
    return _delete_private_scene_impl(scene_id, identity, db)


@router.post("/scenes/{scene_id}/delete")
def delete_private_scene_post_for_avatar(
    scene_id: str,
    identity: SLIdentity = Depends(require_sl_avatar),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """POST alias for deleting a private scene (used by SL Viewer HTTP client)."""
    return _delete_private_scene_impl(scene_id, identity, db)


class InRealmAiChatTurn(BaseModel):
    role: str = Field(default="user", max_length=16)
    content: str = Field(default="", max_length=2000)


class InRealmAiChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    history: list[InRealmAiChatTurn] = Field(default_factory=list, max_length=20)
    avatar_name: str = Field(default="", max_length=128)
    region_name: str = Field(default="", max_length=128)
    scene_name: str = Field(default="", max_length=128)


def _builtin_inrealm_ai_reply(msg: str, scene_name: str = "", region_name: str = "") -> str:
    low = msg.lower()
    is_en = all(ord(c) < 128 for c in msg.strip()) and len(msg.strip()) > 3
    if any(k in low for k in ("basic", "full", "价格", "付费", "费用", "续费", "套餐", "升级", "降级", "l$", "price", "plan")):
        return (
            "InRealm has two Parcel License tiers:\n"
            "• Basic (L$25/week): Ocean, Land (4 seasons + barley autumn + snow winter), and Desert (sand tint).\n"
            "• Full (L$65/week): All official 3D scenes + full access to Basic scenes directly.\n"
            "Manage balance, rebind parcel, or add parcels in Account / 账户."
            if is_en else
            "InRealm 有两档 Parcel License：\n"
            "• Basic（L$25/周）：海洋、陆地（支持春夏秋冬、秋季大麦田、冬季雪原）和沙漠（可调白→金黄沙色）。\n"
            "• Full（L$65/周）：全部官方 3D 场景，且可直接免费使用所有 Basic 场景。\n"
            "余额充值、改绑地块或新增地块都在「账户 / Account」里操作。"
        )
    if any(k in low for k in ("天气", "季节", "同步", "下雨", "下雪", "太阳", "天空", "weather", "season", "sky", "rain", "snow", "sync")):
        return (
            "Open Scene 环境设置 to adjust 天空 (sun/time) and 天气 (Clear/Cloudy/Rain/Snow/Thunder/Haze) separately.\n"
            "In the main InRealm panel, you can sync local time/weather/season (only enabled for scenes supporting seasons) or click 取消 to reset to Spring + Clear."
            if is_en else
            "「天空」和「天气」已拆分为独立标签页，可在「环境设置」里分别调节。\n"
            "在主面板勾选「同步所在地」可按城市或 IP 自动同步昼夜/天气/季节（不支持四季的海岛不会强制切季节），点「取消」即可恢复春天+晴天。"
        )
    if any(k in low for k in ("海", "水", "玻璃海", "波浪", "陆地", "草", "沙漠", "沙", "water", "ocean", "glass", "land", "grass", "desert")):
        return (
            "In Official Scenes → Basic:\n"
            "• Ocean: adjust Glass Sea clarity, wave height, water level, and tint.\n"
            "• Land: switch 春/夏/秋(Barley)/冬, slope height, grass density/height, and wildflower ratio.\n"
            "• Desert: adjust dune slope and sand color from white gypsum to golden Sahara."
            if is_en else
            "在「官方场景 → Basic 基础」里可以按场景调节专属参数：\n"
            "• Ocean 海：玻璃海透明度、波浪高度、水位与海水色调。\n"
            "• Land 陆地：春/夏/秋（金黄麦田）/冬切换、地面起伏、草地密度/高度与野花比例。\n"
            "• Desert 沙漠：沙丘起伏与沙色（白沙 → 金黄）。"
        )
    if any(k in low for k in ("串流", "手机", "sidecar", "掉线", "图标", "stream", "mobile", "phone")):
        return (
            "Open 更多工具 → 手机串流 (InRealm Stream) to stream Viewer to your phone.\n"
            "If the bottom toolbar ever hides after a disconnect, press Ctrl+Shift+U or restart Viewer (auto-recovery is built in)."
            if is_en else
            "在「更多工具 → 手机串流 (InRealm Stream)」可把画面串流到手机浏览器操作。\n"
            "如果中途掉线导致底部工具栏隐藏，按 Ctrl+Shift+U 可立即恢复，重启 Viewer 也会自动恢复。"
        )
    if any(k in low for k in ("备份", "回滚", "导出", "zip", "backup", "rollback", "export")):
        return (
            "You can view revision history, rollback to any previous version, or export a full scene ZIP in the Web Owner Dashboard (inrealm.cc/admin)."
            if is_en else
            "你可以在网页后台（inrealm.cc/admin → 4. 发布与导出）查看场景版本历史、一键回滚到历史版本，或导出完整场景 ZIP 备份。"
        )
    if any(k in low for k in ("私人", "private", "创建", "create", "保存", "rez", "derez")):
        return (
            "In 私人场景 (Private Scenes): click Create Scene to place assets, enter a scene name, and click Save as My Scene; then select it in the list and click Rez Scene."
            if is_en else
            "在「私人场景」里：点 Create Scene 进入资产布置，摆好后填场景名称并点 Save as My Scene，保存后回到列表选中即可 Rez / Derez。"
        )
    ctx = f"（当前区域: {region_name or '未知'}，场景: {scene_name or '无'}）" if not is_en else f" (Region: {region_name or 'N/A'}, Scene: {scene_name or 'None'})"
    return (
        f"Hi! I'm InRealm AI{ctx}. Ask me about Basic/Full/Private scenes, Ocean/Land/Desert settings, Weather & Season sync, Parcel Licenses, Mobile Stream, or Scene Backup/Rollback."
        if is_en else
        f"你好！我是 InRealm AI 助手{ctx}。\n你可以直接问我：\n• Basic / Full / 私人场景怎么用或收费\n• 玻璃海、陆地四季、沙漠沙色怎么调\n• 天气/昼夜同步与重置\n• Parcel 改绑/新增、手机串流或场景备份回滚"
    )


@router.post("/ai/chat")
def inrealm_ai_chat(body: InRealmAiChatRequest) -> dict[str, Any]:
    """In-viewer AI support chat endpoint (uses Gemini/OpenAI when configured, else built-in InRealm assistant)."""
    import httpx
    import logging

    msg = body.message.strip()
    if not msg:
        return {"reply": "请输入你想咨询的问题。", "source": "builtin"}

    system_prompt = (
        "You are InRealm AI, a concise, friendly in-viewer support assistant for InRealm2 "
        "(a hybrid 3D scene & rendering layer for Second Life Viewer). "
        "Reply in the same language as the user (Chinese or English), keep answers short and practical (2-6 lines). "
        f"Current context: avatar={body.avatar_name or 'unknown'}, region={body.region_name or 'unknown'}, "
        f"scene={body.scene_name or 'none'}. "
        "Key facts: Basic (L$25/week) includes Ocean/Land(4 seasons + golden barley autumn + snow winter)/Desert(white-to-gold sand tint); "
        "Full (L$65/week) includes all official 3D scenes AND full access to Basic; "
        "Private scenes are created via Create Scene -> Save as My Scene; "
        "Weather and Sky are separate tabs in Scene 环境设置; "
        "Account floater manages balance, rebind parcel, and add parcel; "
        "Web dashboard inrealm.cc/admin supports scene revision rollback and ZIP export; "
        "Sidecar mobile streaming is under 更多工具 -> 手机串流, and Ctrl+Shift+U restores hidden UI."
    )

    gemini_key = (os.getenv("INREALM_GEMINI_API_KEY") or os.getenv("GEMINI_API_KEY") or "").strip()
    if gemini_key:
        try:
            contents: list[dict[str, Any]] = []
            for turn in body.history[-10:]:
                text = (turn.content or "").strip()
                if not text:
                    continue
                role = "model" if turn.role == "assistant" else "user"
                contents.append({"role": role, "parts": [{"text": text}]})
            contents.append({"role": "user", "parts": [{"text": msg}]})
            payload = {
                "system_instruction": {"parts": [{"text": system_prompt}]},
                "contents": contents,
                "generationConfig": {"temperature": 0.6, "maxOutputTokens": 512},
            }
            url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={gemini_key}"
            with httpx.Client(timeout=20.0) as client:
                resp = client.post(url, json=payload)
                if resp.status_code == 200:
                    data = resp.json()
                    cands = data.get("candidates") or []
                    if cands:
                        parts = (cands[0].get("content") or {}).get("parts") or []
                        reply_text = "".join(str(p.get("text") or "") for p in parts).strip()
                        if reply_text:
                            return {"reply": reply_text, "source": "gemini"}
        except Exception as exc:
            logging.getLogger(__name__).warning("inrealm_ai_chat gemini call failed: %s", exc)

    openai_key = (os.getenv("INREALM_OPENAI_API_KEY") or os.getenv("OPENAI_API_KEY") or "").strip()
    if openai_key:
        try:
            messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
            for turn in body.history[-10:]:
                text = (turn.content or "").strip()
                if not text:
                    continue
                messages.append({"role": "assistant" if turn.role == "assistant" else "user", "content": text})
            messages.append({"role": "user", "content": msg})
            with httpx.Client(timeout=20.0) as client:
                resp = client.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {openai_key}"},
                    json={"model": "gpt-4o-mini", "messages": messages, "max_tokens": 512},
                )
                if resp.status_code == 200:
                    data = resp.json()
                    choices = data.get("choices") or []
                    if choices:
                        reply_text = str((choices[0].get("message") or {}).get("content") or "").strip()
                        if reply_text:
                            return {"reply": reply_text, "source": "openai"}
        except Exception as exc:
            logging.getLogger(__name__).warning("inrealm_ai_chat openai call failed: %s", exc)

    return {
        "reply": _builtin_inrealm_ai_reply(msg, scene_name=body.scene_name, region_name=body.region_name),
        "source": "builtin",
    }


def _ensure_private_assets_table(db: Session) -> None:
    db.execute(text("""
        CREATE TABLE IF NOT EXISTS inrealm_private_assets (
            id VARCHAR(64) PRIMARY KEY,
            name VARCHAR(128) NOT NULL,
            category VARCHAR(32) NOT NULL DEFAULT 'temperate',
            layer VARCHAR(32) NOT NULL DEFAULT 'tree',
            glb_sha256 VARCHAR(64) NOT NULL,
            glb_size_bytes INTEGER NOT NULL DEFAULT 0,
            thumb_sha256 VARCHAR(64) NOT NULL DEFAULT '',
            thumb_media_type VARCHAR(64) NOT NULL DEFAULT 'image/webp',
            min_spacing DOUBLE PRECISION NOT NULL DEFAULT 2.5,
            scale_min DOUBLE PRECISION NOT NULL DEFAULT 0.85,
            scale_max DOUBLE PRECISION NOT NULL DEFAULT 1.20,
            sink DOUBLE PRECISION NOT NULL DEFAULT 0.15,
            enabled BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL
        )
    """))
    db.commit()


def _serialize_private_asset_row(row: Any) -> dict[str, Any]:
    asset_id = str(row[0])
    has_thumb = bool(row[6])
    return {
        "id": asset_id,
        "name": str(row[1]),
        "category": str(row[2]),
        "biome": str(row[2]),
        "layer": str(row[3]),
        "glb_sha256": str(row[4]),
        "size_bytes": int(row[5] or 0),
        "sizeKB": round(int(row[5] or 0) / 1024.0, 1),
        "has_thumb": has_thumb,
        "glb_url": f"/api/v1/inrealm/public/private-assets/{asset_id}/glb",
        "thumb_url": f"/api/v1/inrealm/public/private-assets/{asset_id}/thumb" if has_thumb else "",
        "min_spacing": float(row[8] if row[8] is not None else 2.5),
        "scale_min": float(row[9] if row[9] is not None else 0.85),
        "scale_max": float(row[10] if row[10] is not None else 1.20),
        "sink": float(row[11] if row[11] is not None else 0.15),
        "enabled": bool(row[12]),
        "created_at": row[13].isoformat() if hasattr(row[13], "isoformat") else str(row[13] or ""),
    }


@router.get("/owner/private-assets")
def owner_list_private_assets(
    db: Session = Depends(get_db),
    _owner_id: str = Depends(require_owner),
) -> dict[str, Any]:
    _ensure_private_assets_table(db)
    rows = db.execute(text("""
        SELECT id, name, category, layer, glb_sha256, glb_size_bytes,
               thumb_sha256, thumb_media_type, min_spacing, scale_min,
               scale_max, sink, enabled, created_at
        FROM inrealm_private_assets
        ORDER BY created_at DESC
    """)).fetchall()
    return {"assets": [_serialize_private_asset_row(r) for r in rows]}


@router.post("/owner/private-assets")
async def owner_upload_private_asset(
    name: str = Form(..., min_length=1, max_length=128),
    category: str = Form(default="temperate"),
    layer: str = Form(default="tree"),
    min_spacing: float = Form(default=2.5),
    scale_min: float = Form(default=0.85),
    scale_max: float = Form(default=1.20),
    sink: float = Form(default=0.15),
    glb_file: UploadFile = File(...),
    thumb_file: UploadFile | None = File(default=None),
    db: Session = Depends(get_db),
    _owner_id: str = Depends(require_owner),
) -> dict[str, Any]:
    _ensure_private_assets_table(db)
    cat = category.strip().lower()
    if cat not in {"temperate", "tropical", "shrub_grass", "rock"}:
        cat = "temperate"
    lyr = layer.strip().lower()
    if lyr not in {"tree", "shrub", "grass", "rock"}:
        lyr = "rock" if cat == "rock" else "tree"

    glb_bytes = await glb_file.read()
    if not glb_bytes:
        raise HTTPException(status_code=422, detail="GLB file is empty")
    if len(glb_bytes) > MAX_ASSET_BYTES:
        raise HTTPException(status_code=413, detail="GLB file exceeds size limit")
    glb_sha = storage.put_bytes(glb_bytes)

    thumb_sha = ""
    thumb_ct = "image/webp"
    if thumb_file is not None:
        thumb_bytes = await thumb_file.read()
        if thumb_bytes:
            if len(thumb_bytes) > 10 * 1024 * 1024:
                raise HTTPException(status_code=413, detail="Thumbnail exceeds 10MB limit")
            thumb_sha = storage.put_bytes(thumb_bytes)
            thumb_ct = (thumb_file.content_type or "image/webp").strip() or "image/webp"

    asset_id = new_opaque_id("pa_", 10)
    now = datetime.now(timezone.utc)
    db.execute(
        text("""
            INSERT INTO inrealm_private_assets (
                id, name, category, layer, glb_sha256, glb_size_bytes,
                thumb_sha256, thumb_media_type, min_spacing, scale_min,
                scale_max, sink, enabled, created_at
            ) VALUES (
                :id, :name, :category, :layer, :glb_sha256, :glb_size_bytes,
                :thumb_sha256, :thumb_media_type, :min_spacing, :scale_min,
                :scale_max, :sink, TRUE, :created_at
            )
        """),
        {
            "id": asset_id,
            "name": name.strip(),
            "category": cat,
            "layer": lyr,
            "glb_sha256": glb_sha,
            "glb_size_bytes": len(glb_bytes),
            "thumb_sha256": thumb_sha,
            "thumb_media_type": thumb_ct,
            "min_spacing": float(min_spacing),
            "scale_min": float(scale_min),
            "scale_max": float(scale_max),
            "sink": float(sink),
            "created_at": now,
        },
    )
    db.commit()
    row = db.execute(
        text("""
            SELECT id, name, category, layer, glb_sha256, glb_size_bytes,
                   thumb_sha256, thumb_media_type, min_spacing, scale_min,
                   scale_max, sink, enabled, created_at
            FROM inrealm_private_assets WHERE id = :id
        """),
        {"id": asset_id},
    ).fetchone()
    return {"ok": True, "asset": _serialize_private_asset_row(row)}


class PrivateAssetPatchRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    category: str | None = None
    layer: str | None = None
    min_spacing: float | None = None
    scale_min: float | None = None
    scale_max: float | None = None
    sink: float | None = None
    enabled: bool | None = None


@router.patch("/owner/private-assets/{asset_id}")
def owner_patch_private_asset(
    asset_id: str,
    body: PrivateAssetPatchRequest,
    db: Session = Depends(get_db),
    _owner_id: str = Depends(require_owner),
) -> dict[str, Any]:
    _ensure_private_assets_table(db)
    existing = db.execute(
        text("SELECT id FROM inrealm_private_assets WHERE id = :id"),
        {"id": asset_id},
    ).fetchone()
    if existing is None:
        raise HTTPException(status_code=404, detail="Private asset not found")
    updates: list[str] = []
    params: dict[str, Any] = {"id": asset_id}
    if body.name is not None:
        updates.append("name = :name")
        params["name"] = body.name.strip()
    if body.category is not None and body.category.strip().lower() in {"temperate", "tropical", "shrub_grass", "rock"}:
        updates.append("category = :category")
        params["category"] = body.category.strip().lower()
    if body.layer is not None and body.layer.strip().lower() in {"tree", "shrub", "grass", "rock"}:
        updates.append("layer = :layer")
        params["layer"] = body.layer.strip().lower()
    if body.min_spacing is not None:
        updates.append("min_spacing = :min_spacing")
        params["min_spacing"] = float(body.min_spacing)
    if body.scale_min is not None:
        updates.append("scale_min = :scale_min")
        params["scale_min"] = float(body.scale_min)
    if body.scale_max is not None:
        updates.append("scale_max = :scale_max")
        params["scale_max"] = float(body.scale_max)
    if body.sink is not None:
        updates.append("sink = :sink")
        params["sink"] = float(body.sink)
    if body.enabled is not None:
        updates.append("enabled = :enabled")
        params["enabled"] = bool(body.enabled)
    if updates:
        db.execute(text(f"UPDATE inrealm_private_assets SET {', '.join(updates)} WHERE id = :id"), params)
        db.commit()
    row = db.execute(
        text("""
            SELECT id, name, category, layer, glb_sha256, glb_size_bytes,
                   thumb_sha256, thumb_media_type, min_spacing, scale_min,
                   scale_max, sink, enabled, created_at
            FROM inrealm_private_assets WHERE id = :id
        """),
        {"id": asset_id},
    ).fetchone()
    return {"ok": True, "asset": _serialize_private_asset_row(row)}


@router.post("/owner/private-assets/{asset_id}/thumb")
async def owner_update_private_asset_thumb(
    asset_id: str,
    thumb_file: UploadFile = File(...),
    db: Session = Depends(get_db),
    _owner_id: str = Depends(require_owner),
) -> dict[str, Any]:
    _ensure_private_assets_table(db)
    existing = db.execute(
        text("SELECT id FROM inrealm_private_assets WHERE id = :id"),
        {"id": asset_id},
    ).fetchone()
    if existing is None:
        raise HTTPException(status_code=404, detail="Private asset not found")
    thumb_bytes = await thumb_file.read()
    if not thumb_bytes:
        raise HTTPException(status_code=422, detail="Thumbnail file is empty")
    if len(thumb_bytes) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Thumbnail exceeds 10MB limit")
    thumb_sha = storage.put_bytes(thumb_bytes)
    thumb_ct = (thumb_file.content_type or "image/webp").strip() or "image/webp"
    db.execute(
        text("""
            UPDATE inrealm_private_assets
            SET thumb_sha256 = :sha, thumb_media_type = :ct
            WHERE id = :id
        """),
        {"sha": thumb_sha, "ct": thumb_ct, "id": asset_id},
    )
    db.commit()
    row = db.execute(
        text("""
            SELECT id, name, category, layer, glb_sha256, glb_size_bytes,
                   thumb_sha256, thumb_media_type, min_spacing, scale_min,
                   scale_max, sink, enabled, created_at
            FROM inrealm_private_assets WHERE id = :id
        """),
        {"id": asset_id},
    ).fetchone()
    return {"ok": True, "asset": _serialize_private_asset_row(row)}


@router.delete("/owner/private-assets/{asset_id}")
def owner_delete_private_asset(
    asset_id: str,
    db: Session = Depends(get_db),
    _owner_id: str = Depends(require_owner),
) -> dict[str, Any]:
    _ensure_private_assets_table(db)
    res = db.execute(text("DELETE FROM inrealm_private_assets WHERE id = :id"), {"id": asset_id})
    db.commit()
    if res.rowcount == 0:
        raise HTTPException(status_code=404, detail="Private asset not found")
    return {"ok": True, "deleted": asset_id}


@router.get("/public/private-assets")
def public_list_private_assets(db: Session = Depends(get_db)) -> dict[str, Any]:
    _ensure_private_assets_table(db)
    rows = db.execute(text("""
        SELECT id, name, category, layer, glb_sha256, glb_size_bytes,
               thumb_sha256, thumb_media_type, min_spacing, scale_min,
               scale_max, sink, enabled, created_at
        FROM inrealm_private_assets
        WHERE enabled = TRUE
        ORDER BY created_at DESC
    """)).fetchall()
    return {"assets": [_serialize_private_asset_row(r) for r in rows]}


@router.get("/public/private-assets/{asset_id}/glb")
def public_get_private_asset_glb(asset_id: str, db: Session = Depends(get_db)) -> Response:
    _ensure_private_assets_table(db)
    row = db.execute(
        text("SELECT glb_sha256 FROM inrealm_private_assets WHERE id = :id"),
        {"id": asset_id},
    ).fetchone()
    if row is None or not row[0]:
        raise HTTPException(status_code=404, detail="Private asset not found")
    data = storage.get_bytes(str(row[0]))
    if data is None:
        raise HTTPException(status_code=404, detail="GLB blob missing")
    return Response(
        content=data,
        media_type="model/gltf-binary",
        headers={"Cache-Control": "public, max-age=86400", "Access-Control-Allow-Origin": "*"},
    )


@router.get("/public/private-assets/{asset_id}/thumb")
def public_get_private_asset_thumb(asset_id: str, db: Session = Depends(get_db)) -> Response:
    _ensure_private_assets_table(db)
    row = db.execute(
        text("SELECT thumb_sha256, thumb_media_type FROM inrealm_private_assets WHERE id = :id"),
        {"id": asset_id},
    ).fetchone()
    if row is None or not row[0]:
        raise HTTPException(status_code=404, detail="Thumbnail not found")
    data = storage.get_bytes(str(row[0]))
    if data is None:
        raise HTTPException(status_code=404, detail="Thumbnail blob missing")
    return Response(
        content=data,
        media_type=str(row[1] or "image/webp"),
        headers={"Cache-Control": "public, max-age=86400", "Access-Control-Allow-Origin": "*"},
    )
