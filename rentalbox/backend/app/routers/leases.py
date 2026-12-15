"""Lease lifecycle, friend/co-tenant management, group bot eject on expiry, and ledger."""
from __future__ import annotations

import json
import secrets
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import Lease, ObjectReturnTask, PaymentLedger, RentalUnit
from ..schemas import (
    AdminCoTenantAddRequest,
    LeaseSummaryOut,
    ManualExtendRequest,
    ObjectReturnTaskOut,
    PaymentLedgerOut,
)
from ..security import require_admin
from ..services.group_bot import dispatch_group_action, eject_all_lease_members
from .units import _ensure_utc, build_lease_summary

router = APIRouter(prefix="/api/v1", tags=["leases"])



def _has_other_active_lease_on_parcel(
    db: Session,
    avatar_uuid: str,
    parcel_uuid: str,
    region_name: str,
    exclude_lease_id: int | None = None,
) -> bool:
    """Prevent returning objects of an avatar who still holds another active lease on the same parcel."""
    active_leases = db.query(Lease).filter(Lease.status.in_(["active", "grace_period"])).all()
    p_norm = (parcel_uuid or "").strip().lower()
    r_norm = (region_name or "").strip().lower()
    for other in active_leases:
        if exclude_lease_id is not None and other.id == exclude_lease_id:
            continue
        u = db.query(RentalUnit).filter(RentalUnit.id == other.unit_id).one_or_none()
        if not u:
            continue
        same_loc = False
        if p_norm and (u.parcel_uuid or "").strip().lower() == p_norm:
            same_loc = True
        elif not p_norm and r_norm and (u.region_name or "").strip().lower() == r_norm:
            same_loc = True
        if not same_loc:
            continue
        if other.tenant_uuid == avatar_uuid:
            return True
        try:
            for item in json.loads(other.co_tenants_json or "[]"):
                if item.get("uuid") == avatar_uuid:
                    return True
        except Exception:
            pass
    return False


def queue_lease_object_returns(
    db: Session,
    unit: RentalUnit,
    lease: Lease,
    reason: str = "lease_expired",
) -> list[ObjectReturnTask]:
    """Queue immediate in-world llReturnObjectsByOwner tasks for tenant + all co-tenants."""
    tasks: list[ObjectReturnTask] = []
    members: list[tuple[str, str]] = []
    seen: set[str] = set()

    if lease.tenant_uuid:
        seen.add(lease.tenant_uuid)
        members.append((lease.tenant_uuid, lease.tenant_name or lease.tenant_uuid))

    try:
        for item in json.loads(lease.co_tenants_json or "[]"):
            uid = (item.get("uuid") or "").strip()
            if uid and uid not in seen:
                seen.add(uid)
                members.append((uid, item.get("name") or uid))
    except Exception:
        pass

    now = datetime.now(timezone.utc)
    for uid, uname in members:
        skip = _has_other_active_lease_on_parcel(
            db, uid, unit.parcel_uuid, unit.region_name, exclude_lease_id=lease.id
        )
        t = ObjectReturnTask(
            unit_id=unit.id,
            lease_id=lease.id,
            unit_code=unit.unit_code,
            parcel_uuid=unit.parcel_uuid or "",
            region_name=unit.region_name or "",
            target_uuid=uid,
            target_name=uname,
            reason=reason,
            status="skipped" if skip else "pending",
            note="Skipped: avatar holds another active lease on this parcel" if skip else "Queued for immediate return",
            executed_at=now if skip else None,
        )
        db.add(t)
        tasks.append(t)
    return tasks


def sweep_expired_leases(db: Session) -> dict[str, int]:
    now = datetime.now(timezone.utc)
    moved_to_grace = 0
    expired_count = 0
    ejected_members = 0
    return_tasks_queued = 0

    leases = db.query(Lease).filter(Lease.status.in_(["active", "grace_period"])).all()
    for lease in leases:
        unit = db.query(RentalUnit).filter(RentalUnit.id == lease.unit_id).one_or_none()
        if not unit:
            continue
        exp = _ensure_utc(lease.expires_at)
        grace_end = exp + timedelta(hours=unit.grace_hours)

        if now >= grace_end:
            lease.status = "expired"
            if unit.status != "maintenance":
                unit.status = "vacant"
            tasks = eject_all_lease_members(db, unit, lease)
            ejected_members += len(tasks)
            r_tasks = queue_lease_object_returns(db, unit, lease, reason="lease_expired")
            return_tasks_queued += sum(1 for rt in r_tasks if rt.status == "pending")
            unit.prim_over_limit = False
            unit.prim_over_limit_since = None
            expired_count += 1
        elif now >= exp and lease.status == "active":
            lease.status = "grace_period"
            if unit.status != "maintenance":
                unit.status = "grace_period"
            moved_to_grace += 1

    db.commit()
    return {
        "moved_to_grace": moved_to_grace,
        "expired_and_released": expired_count,
        "group_eject_tasks": ejected_members,
        "object_return_tasks": return_tasks_queued,
    }


@router.get("/leases", response_model=list[LeaseSummaryOut])
def list_leases(
    active_only: bool = True,
    _: str = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[LeaseSummaryOut]:
    q = db.query(Lease)
    if active_only:
        q = q.filter(Lease.status.in_(["active", "grace_period"]))
    rows = q.order_by(Lease.expires_at.asc()).all()
    result: list[LeaseSummaryOut] = []
    for lease in rows:
        unit = db.query(RentalUnit).filter(RentalUnit.id == lease.unit_id).one_or_none()
        if unit:
            result.append(build_lease_summary(lease, unit))
    return result


@router.post("/leases/sweep")
def trigger_lease_sweep(
    _: str = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, int]:
    return sweep_expired_leases(db)


@router.post("/leases/{lease_id}/extend", response_model=LeaseSummaryOut)
def manual_extend_lease(
    lease_id: int,
    body: ManualExtendRequest,
    _: str = Depends(require_admin),
    db: Session = Depends(get_db),
) -> LeaseSummaryOut:
    lease = db.query(Lease).filter(Lease.id == lease_id).one_or_none()
    if not lease or lease.status not in {"active", "grace_period"}:
        raise HTTPException(status_code=404, detail="Active lease not found")
    unit = db.query(RentalUnit).filter(RentalUnit.id == lease.unit_id).one()

    now = datetime.now(timezone.utc)
    base_time = max(now, _ensure_utc(lease.expires_at))
    lease.expires_at = base_time + timedelta(days=body.days)
    lease.status = "active"
    if unit.status != "maintenance":
        unit.status = "occupied"

    db.add(
        PaymentLedger(
            tx_id=f"admin_{secrets.token_hex(8)}",
            unit_id=unit.id,
            lease_id=lease.id,
            payer_uuid=lease.tenant_uuid,
            payer_name=lease.tenant_name,
            amount_linden=0,
            weeks_added=round(body.days / 7.0, 2),
            source="admin_manual",
            note=body.note,
        )
    )
    db.commit()
    db.refresh(lease)
    return build_lease_summary(lease, unit)


@router.post("/leases/{lease_id}/terminate", response_model=LeaseSummaryOut)
def terminate_lease(
    lease_id: int,
    _: str = Depends(require_admin),
    db: Session = Depends(get_db),
) -> LeaseSummaryOut:
    lease = db.query(Lease).filter(Lease.id == lease_id).one_or_none()
    if not lease:
        raise HTTPException(status_code=404, detail="Lease not found")
    unit = db.query(RentalUnit).filter(RentalUnit.id == lease.unit_id).one()
    lease.status = "terminated"
    if unit.status != "maintenance":
        unit.status = "vacant"
    eject_all_lease_members(db, unit, lease)
    queue_lease_object_returns(db, unit, lease, reason="lease_terminated")
    unit.prim_over_limit = False
    unit.prim_over_limit_since = None
    db.commit()
    db.refresh(lease)
    return build_lease_summary(lease, unit)


@router.post("/leases/{lease_id}/co-tenants", response_model=LeaseSummaryOut)
def admin_add_co_tenant(
    lease_id: int,
    body: AdminCoTenantAddRequest,
    _: str = Depends(require_admin),
    db: Session = Depends(get_db),
) -> LeaseSummaryOut:
    lease = db.query(Lease).filter(Lease.id == lease_id).one_or_none()
    if not lease or lease.status not in {"active", "grace_period"}:
        raise HTTPException(status_code=404, detail="Active lease not found")
    unit = db.query(RentalUnit).filter(RentalUnit.id == lease.unit_id).one()
    co_list = json.loads(lease.co_tenants_json or "[]")
    uid = body.avatar_uuid.strip()
    name = body.avatar_name.strip() or uid
    if all(item["uuid"] != uid for item in co_list):
        if len(co_list) >= unit.max_co_tenants:
            raise HTTPException(status_code=400, detail=f"Max friends limit ({unit.max_co_tenants}) reached")
        co_list.append({"uuid": uid, "name": name})
        lease.co_tenants_json = json.dumps(co_list)
    dispatch_group_action(db, unit, lease, "invite", uid, name)
    db.commit()
    db.refresh(lease)
    return build_lease_summary(lease, unit)


@router.delete("/leases/{lease_id}/co-tenants/{avatar_uuid}", response_model=LeaseSummaryOut)
def admin_remove_co_tenant(
    lease_id: int,
    avatar_uuid: str,
    _: str = Depends(require_admin),
    db: Session = Depends(get_db),
) -> LeaseSummaryOut:
    lease = db.query(Lease).filter(Lease.id == lease_id).one_or_none()
    if not lease or lease.status not in {"active", "grace_period"}:
        raise HTTPException(status_code=404, detail="Active lease not found")
    unit = db.query(RentalUnit).filter(RentalUnit.id == lease.unit_id).one()
    co_list = json.loads(lease.co_tenants_json or "[]")
    removed_name = avatar_uuid
    next_list = []
    for item in co_list:
        if item["uuid"] == avatar_uuid:
            removed_name = item.get("name") or avatar_uuid
        else:
            next_list.append(item)
    lease.co_tenants_json = json.dumps(next_list)
    dispatch_group_action(db, unit, lease, "eject", avatar_uuid, removed_name)
    db.commit()
    db.refresh(lease)
    return build_lease_summary(lease, unit)


@router.post("/leases/{lease_id}/reinvite")
def admin_reinvite_lease_members(
    lease_id: int,
    _: str = Depends(require_admin),
    db: Session = Depends(get_db),
) -> dict[str, int]:
    lease = db.query(Lease).filter(Lease.id == lease_id).one_or_none()
    if not lease or lease.status not in {"active", "grace_period"}:
        raise HTTPException(status_code=404, detail="Active lease not found")
    unit = db.query(RentalUnit).filter(RentalUnit.id == lease.unit_id).one()
    count = 0
    dispatch_group_action(db, unit, lease, "invite", lease.tenant_uuid, lease.tenant_name)
    count += 1
    for item in json.loads(lease.co_tenants_json or "[]"):
        dispatch_group_action(db, unit, lease, "invite", item["uuid"], item.get("name") or item["uuid"])
        count += 1
    db.commit()
    return {"invited_count": count}


@router.get("/ledger", response_model=list[PaymentLedgerOut])
def list_ledger(
    limit: int = 100,
    _: str = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[PaymentLedgerOut]:
    rows = db.query(PaymentLedger).order_by(PaymentLedger.id.desc()).limit(min(limit, 500)).all()
    unit_map = {u.id: u.unit_code for u in db.query(RentalUnit).all()}
    return [
        PaymentLedgerOut(
            id=r.id,
            tx_id=r.tx_id,
            unit_id=r.unit_id,
            unit_code=unit_map.get(r.unit_id, str(r.unit_id)),
            lease_id=r.lease_id,
            payer_uuid=r.payer_uuid,
            payer_name=r.payer_name,
            amount_linden=r.amount_linden,
            weeks_added=r.weeks_added,
            source=r.source,
            note=r.note,
            created_at=_ensure_utc(r.created_at),
        )
        for r in rows
    ]


@router.get("/returns", response_model=list[ObjectReturnTaskOut])
def list_object_returns(
    limit: int = 100,
    _: str = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[ObjectReturnTaskOut]:
    rows = db.query(ObjectReturnTask).order_by(ObjectReturnTask.id.desc()).limit(min(limit, 500)).all()
    return [
        ObjectReturnTaskOut(
            id=r.id,
            unit_code=r.unit_code,
            lease_id=r.lease_id,
            parcel_uuid=r.parcel_uuid,
            region_name=r.region_name,
            target_uuid=r.target_uuid,
            target_name=r.target_name,
            reason=r.reason,
            status=r.status,
            note=r.note,
            created_at=_ensure_utc(r.created_at),
            executed_at=_ensure_utc(r.executed_at) if r.executed_at else None,
        )
        for r in rows
    ]


@router.post("/returns/{task_id}/requeue", response_model=ObjectReturnTaskOut)
def requeue_object_return(
    task_id: int,
    _: str = Depends(require_admin),
    db: Session = Depends(get_db),
) -> ObjectReturnTaskOut:
    r = db.query(ObjectReturnTask).filter(ObjectReturnTask.id == task_id).one_or_none()
    if not r:
        raise HTTPException(status_code=404, detail="Return task not found")
    r.status = "pending"
    r.note = "Requeued by admin"
    r.executed_at = None
    db.commit()
    db.refresh(r)
    return ObjectReturnTaskOut(
        id=r.id,
        unit_code=r.unit_code,
        lease_id=r.lease_id,
        parcel_uuid=r.parcel_uuid,
        region_name=r.region_name,
        target_uuid=r.target_uuid,
        target_name=r.target_name,
        reason=r.reason,
        status=r.status,
        note=r.note,
        created_at=_ensure_utc(r.created_at),
        executed_at=None,
    )
