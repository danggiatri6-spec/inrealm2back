"""Admin endpoints for Rental Units and Dashboard KPIs."""
from __future__ import annotations

import json
import re
from urllib.parse import quote, unquote
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import BoxDeployCommand, Lease, PaymentLedger, RentalUnit
from ..schemas import (
    BatchReplicateRequest,
    BatchReplicateResponse,
    CloneSpecItem,
    DeployCommandOut,
    CoTenantItem,
    DashboardStatsOut,
    LeaseSummaryOut,
    RentalUnitCreate,
    RentalUnitOut,
    RentalUnitUpdate,
)
from ..security import require_admin

router = APIRouter(prefix="/api/v1", tags=["units"])


def _ensure_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def build_lease_summary(lease: Lease, unit: RentalUnit) -> LeaseSummaryOut:
    now = datetime.now(timezone.utc)
    exp = _ensure_utc(lease.expires_at)
    remaining = max(0, int((exp - now).total_seconds()))
    try:
        co_list = [CoTenantItem(**item) for item in json.loads(lease.co_tenants_json or "[]")]
    except Exception:
        co_list = []
    return LeaseSummaryOut(
        id=lease.id,
        unit_id=unit.id,
        unit_code=unit.unit_code,
        unit_name=unit.name,
        tenant_uuid=lease.tenant_uuid,
        tenant_name=lease.tenant_name,
        co_tenants=co_list,
        status=lease.status,
        started_at=_ensure_utc(lease.started_at),
        expires_at=exp,
        remaining_seconds=remaining,
        total_paid_linden=lease.total_paid_linden,
        extra_prims=lease.extra_prims,
        effective_prim_allowance=unit.prim_allowance + lease.extra_prims,
    )


def build_unit_out(db: Session, unit: RentalUnit) -> RentalUnitOut:
    now = datetime.now(timezone.utc)
    box_online = False
    if unit.box_last_seen_at is not None:
        delta = (now - _ensure_utc(unit.box_last_seen_at)).total_seconds()
        box_online = delta <= 180  # 3 minutes online window for 60s LSL heartbeat

    active_lease = (
        db.query(Lease)
        .filter(Lease.unit_id == unit.id, Lease.status.in_(["active", "grace_period"]))
        .order_by(Lease.id.desc())
        .first()
    )
    return RentalUnitOut(
        id=unit.id,
        unit_code=unit.unit_code,
        name=unit.name,
        region_name=unit.region_name,
        parcel_name=unit.parcel_name,
        parcel_uuid=unit.parcel_uuid,
        slurl=unit.slurl,
        prim_allowance=unit.prim_allowance,
        price_per_week=unit.price_per_week,
        min_weeks=unit.min_weeks,
        max_weeks=unit.max_weeks,
        grace_hours=unit.grace_hours,
        group_uuid=unit.group_uuid,
        group_role_uuid=unit.group_role_uuid,
        no_rez_role_uuid=unit.no_rez_role_uuid,
        max_co_tenants=unit.max_co_tenants,
        extra_prim_price_per_week=unit.extra_prim_price_per_week,
        max_extra_prims=unit.max_extra_prims,
        prim_return_grace_hours=unit.prim_return_grace_hours,
        current_prim_usage=unit.current_prim_usage,
        prim_over_limit=unit.prim_over_limit,
        prim_over_limit_since=unit.prim_over_limit_since,
        prim_last_checked_at=unit.prim_last_checked_at,
        status=unit.status,
        box_online=box_online,
        box_object_key=unit.box_object_key,
        box_position=unit.box_position,
        box_last_seen_at=unit.box_last_seen_at,
        active_lease=build_lease_summary(active_lease, unit) if active_lease else None,
    )


@router.get("/dashboard", response_model=DashboardStatsOut)
def get_dashboard(
    _: str = Depends(require_admin),
    db: Session = Depends(get_db),
) -> DashboardStatsOut:
    now = datetime.now(timezone.utc)
    units = db.query(RentalUnit).all()
    online_boxes = sum(
        1 for u in units
        if u.box_last_seen_at and (now - _ensure_utc(u.box_last_seen_at)).total_seconds() <= 180
    )
    expiring_soon = (
        db.query(Lease)
        .filter(
            Lease.status.in_(["active", "grace_period"]),
            Lease.expires_at <= now + timedelta(hours=24),
        )
        .count()
    )
    revenue = db.query(func.coalesce(func.sum(PaymentLedger.amount_linden), 0)).scalar() or 0
    return DashboardStatsOut(
        total_units=len(units),
        vacant_units=sum(1 for u in units if u.status == "vacant"),
        occupied_units=sum(1 for u in units if u.status == "occupied"),
        grace_units=sum(1 for u in units if u.status == "grace_period"),
        online_boxes=online_boxes,
        expiring_within_24h=expiring_soon,
        total_revenue_linden=int(revenue),
    )


@router.post("/units", response_model=RentalUnitOut, status_code=201)
def create_unit(
    body: RentalUnitCreate,
    _: str = Depends(require_admin),
    db: Session = Depends(get_db),
) -> RentalUnitOut:
    exists = db.query(RentalUnit).filter(RentalUnit.unit_code == body.unit_code).one_or_none()
    if exists:
        raise HTTPException(status_code=409, detail="unit_code already exists")
    data = body.model_dump()
    parsed_lm = _parse_slurl_or_landmark(data.get("slurl", ""), data.get("region_name", ""))
    if parsed_lm is not None:
        lm_region, lm_x, lm_y, lm_z = parsed_lm
        data["slurl"] = _build_slurl(lm_region, lm_x, lm_y, lm_z)
        if not data.get("region_name"):
            data["region_name"] = lm_region
    unit = RentalUnit(**data)
    db.add(unit)
    db.commit()
    db.refresh(unit)
    return build_unit_out(db, unit)


@router.get("/units", response_model=list[RentalUnitOut])
def list_units(
    _: str = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[RentalUnitOut]:
    units = db.query(RentalUnit).order_by(RentalUnit.unit_code.asc()).all()
    return [build_unit_out(db, u) for u in units]


@router.patch("/units/{unit_id}", response_model=RentalUnitOut)
def update_unit(
    unit_id: int,
    body: RentalUnitUpdate,
    _: str = Depends(require_admin),
    db: Session = Depends(get_db),
) -> RentalUnitOut:
    unit = db.query(RentalUnit).filter(RentalUnit.id == unit_id).one_or_none()
    if not unit:
        raise HTTPException(status_code=404, detail="Rental unit not found")
    for k, v in body.model_dump(exclude_unset=True).items():
        setattr(unit, k, v)
    db.commit()
    db.refresh(unit)
    return build_unit_out(db, unit)


@router.delete("/units/{unit_id}", status_code=204)
def delete_unit(
    unit_id: int,
    _: str = Depends(require_admin),
    db: Session = Depends(get_db),
) -> None:
    unit = db.query(RentalUnit).filter(RentalUnit.id == unit_id).one_or_none()
    if not unit:
        raise HTTPException(status_code=404, detail="Rental unit not found")
    db.delete(unit)
    db.commit()



def _fmt_coord(val: float) -> str:
    rounded = round(float(val), 1)
    if abs(rounded - round(rounded)) < 1e-6:
        return str(int(round(rounded)))
    return f"{rounded:.1f}"


def _build_slurl(region_name: str, x: float, y: float, z: float) -> str:
    clean_region = region_name.strip()
    if not clean_region:
        return ""
    clamped_z = max(1.0, min(4090.0, float(z)))
    encoded_region = quote(clean_region, safe="")
    return f"http://maps.secondlife.com/secondlife/{encoded_region}/{_fmt_coord(x)}/{_fmt_coord(y)}/{_fmt_coord(clamped_z)}"


def _parse_slurl_or_landmark(raw: str, fallback_region: str = "") -> tuple[str, float, float, float] | None:
    """Parse common SL Landmark / SLURL formats into (region_name, x, y, z):
    - http(s)://maps.secondlife.com/secondlife/Region/128/128/500
    - secondlife://Region/128/128/500
    - secondlife:///app/teleport/Region/128/128/500
    - Region/128/128/500 or Region (128, 128, 500)
    - <128, 128, 500> (uses fallback_region)
    """
    text = (raw or "").strip()
    if not text:
        return None

    # 1. URL-style SLURLs
    m_url = re.match(
        r"^(?:https?://maps\.secondlife\.com/secondlife/|secondlife:///app/teleport/|secondlife://)([^/]+)/(-?\d+(?:\.\d+)?)/(-?\d+(?:\.\d+)?)/(-?\d+(?:\.\d+)?)/?$",
        text,
        flags=re.IGNORECASE,
    )
    if m_url:
        return (
            unquote(m_url.group(1)).strip(),
            float(m_url.group(2)),
            float(m_url.group(3)),
            float(m_url.group(4)),
        )

    # 2. Region/X/Y/Z
    m_slash = re.match(
        r"^([^/]+)/(-?\d+(?:\.\d+)?)/(-?\d+(?:\.\d+)?)/(-?\d+(?:\.\d+)?)$",
        text,
    )
    if m_slash:
        return (
            unquote(m_slash.group(1)).strip(),
            float(m_slash.group(2)),
            float(m_slash.group(3)),
            float(m_slash.group(4)),
        )

    # 3. Region (X, Y, Z) or Region <X, Y, Z>
    m_paren = re.match(
        r"^(.+?)\s*[\(<]\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*[\)>]$",
        text,
    )
    if m_paren:
        return (
            m_paren.group(1).strip(),
            float(m_paren.group(2)),
            float(m_paren.group(3)),
            float(m_paren.group(4)),
        )

    # 4. Bare vector <X, Y, Z>
    m_vec = re.match(
        r"^<?\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*>?$",
        text,
    )
    if m_vec and fallback_region.strip():
        return (
            fallback_region.strip(),
            float(m_vec.group(1)),
            float(m_vec.group(2)),
            float(m_vec.group(3)),
        )
    return None


def _parse_unit_code_pattern(unit_code: str) -> tuple[str, int, int]:
    """Parse e.g. 'SKY-101' -> ('SKY-', 101, 3); 'BOX1' -> ('BOX', 1, 1); 'LOT' -> ('LOT-', 1, 2)."""
    m = re.match(r"^(.*?)(\d+)$", unit_code.strip())
    if m:
        prefix, num_str = m.group(1), m.group(2)
        return prefix, int(num_str), len(num_str)
    return f"{unit_code.strip()}-", 1, 2


@router.post("/units/batch-replicate", response_model=BatchReplicateResponse, status_code=201)
def batch_replicate_units(
    body: BatchReplicateRequest,
    _: str = Depends(require_admin),
    db: Session = Depends(get_db),
) -> BatchReplicateResponse:
    """Create (total_count - 1) cloned RentalUnits and queue vertical self-replication commands
    for both the Master Rental Box and Master Skybox Hub / Rezzer."""
    master = (
        db.query(RentalUnit)
        .filter(RentalUnit.unit_code == body.master_unit_code.strip())
        .one_or_none()
    )
    if not master:
        raise HTTPException(status_code=404, detail=f"Master unit '{body.master_unit_code}' not found")
    if abs(body.height_step) < 1.0:
        raise HTTPException(status_code=400, detail="height_step magnitude must be at least 1.0 meter")

    # Parse first skybox landmark (from request override or master.slurl)
    raw_landmark = body.master_slurl.strip() or (master.slurl or "").strip()
    parsed_lm = _parse_slurl_or_landmark(raw_landmark, master.region_name or "")
    if raw_landmark and parsed_lm is None:
        raise HTTPException(
            status_code=400,
            detail="Invalid master_slurl format. Expected e.g. http://maps.secondlife.com/secondlife/Region/128/128/500",
        )
    if parsed_lm is not None:
        lm_region, lm_x, lm_y, lm_z = parsed_lm
        master.slurl = _build_slurl(lm_region, lm_x, lm_y, lm_z)
        if not master.region_name:
            master.region_name = lm_region
        db.add(master)

    # Region-based numbering starting at #1 from the lowest floor:
    # e.g., Region = "AAA" -> Floor 1: "AAA #1", Floor 2: "AAA #2", ...
    region_label = (master.region_name or "").strip()
    if not region_label and parsed_lm is not None:
        region_label = parsed_lm[0]
    safe_region_code = re.sub(r"[^A-Za-z0-9_-]+", "_", region_label).strip("_") if region_label else ""

    parsed_prefix, parsed_start, parsed_pad = _parse_unit_code_pattern(master.unit_code)
    if body.code_prefix != "":
        prefix = body.code_prefix
    elif safe_region_code:
        prefix = f"{safe_region_code}-"
    else:
        prefix = parsed_prefix

    start_num = body.start_number if body.start_number is not None else 1
    pad = body.zero_pad if body.zero_pad is not None else 1
    base_name = body.name_prefix.strip() or region_label or re.sub(r"\s*#?\d+$", "", master.name).strip() or master.name

    # Ensure floor #1 (master) also carries the standardized "{Region} #1" display label
    master_num_str = str(start_num).zfill(pad) if pad > 1 else str(start_num)
    master.name = f"{base_name} #{master_num_str}"
    db.add(master)

    clones: list[CloneSpecItem] = []
    created_units: list[str] = []

    for i in range(1, body.total_count):
        seq_num = start_num + i
        num_str = str(seq_num).zfill(pad) if pad > 1 else str(seq_num)
        new_code = f"{prefix}{num_str}"
        new_name = f"{base_name} #{num_str}"
        z_offset = round(i * body.height_step, 3)
        b_id = (body.start_binding_id + i) if body.start_binding_id > 0 else 0

        clone_slurl = master.slurl
        if parsed_lm is not None:
            lm_region, lm_x, lm_y, lm_z = parsed_lm
            clone_slurl = _build_slurl(lm_region, lm_x, lm_y, lm_z + z_offset)

        existing = db.query(RentalUnit).filter(RentalUnit.unit_code == new_code).one_or_none()
        if existing is None:
            unit = RentalUnit(
                unit_code=new_code,
                name=new_name,
                region_name=master.region_name,
                parcel_name=master.parcel_name,
                parcel_uuid=master.parcel_uuid,
                slurl=clone_slurl,
                prim_allowance=master.prim_allowance,
                price_per_week=master.price_per_week,
                min_weeks=master.min_weeks,
                max_weeks=master.max_weeks,
                grace_hours=master.grace_hours,
                group_uuid=master.group_uuid,
                group_role_uuid=master.group_role_uuid,
                no_rez_role_uuid=master.no_rez_role_uuid,
                max_co_tenants=master.max_co_tenants,
                extra_prim_price_per_week=master.extra_prim_price_per_week,
                max_extra_prims=master.max_extra_prims,
                prim_return_grace_hours=master.prim_return_grace_hours,
                status="vacant",
            )
            db.add(unit)
            created_units.append(new_code)
        elif clone_slurl:
            existing.slurl = clone_slurl
            if master.region_name and not existing.region_name:
                existing.region_name = master.region_name
            db.add(existing)

        clones.append(
            CloneSpecItem(
                unit_code=new_code,
                name=new_name,
                floor_index=i + 1,
                z_offset=z_offset,
                binding_id=b_id,
                slurl=clone_slurl,
            )
        )

    clones_json = json.dumps([c.model_dump() for c in clones])
    command_ids: list[int] = []

    target_types: list[str] = []
    if body.deploy_rental_box:
        target_types.append("rental_box")
    if body.deploy_skybox_hub:
        target_types.append("skybox_hub")

    for t_type in target_types:
        cmd = BoxDeployCommand(
            master_unit_code=master.unit_code,
            target_type=t_type,
            total_count=body.total_count,
            height_step=body.height_step,
            clones_json=clones_json,
            status="pending",
        )
        db.add(cmd)
        db.flush()
        command_ids.append(cmd.id)

    db.commit()
    return BatchReplicateResponse(
        ok=True,
        master_unit_code=master.unit_code,
        master_name=master.name,
        master_slurl=master.slurl or "",
        total_count=body.total_count,
        height_step=body.height_step,
        created_units=created_units,
        clones=clones,
        command_ids=command_ids,
    )


@router.get("/deploy-commands", response_model=list[DeployCommandOut])
def list_deploy_commands(
    limit: int = 50,
    _: str = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[DeployCommandOut]:
    rows = (
        db.query(BoxDeployCommand)
        .order_by(BoxDeployCommand.id.desc())
        .limit(min(limit, 200))
        .all()
    )
    out: list[DeployCommandOut] = []
    for r in rows:
        try:
            clones = [CloneSpecItem(**c) for c in json.loads(r.clones_json or "[]")]
        except Exception:
            clones = []
        out.append(
            DeployCommandOut(
                id=r.id,
                master_unit_code=r.master_unit_code,
                target_type=r.target_type,
                total_count=r.total_count,
                height_step=r.height_step,
                clones=clones,
                status=r.status,
                created_at=_ensure_utc(r.created_at),
                dispatched_at=_ensure_utc(r.dispatched_at) if r.dispatched_at else None,
            )
        )
    return out
