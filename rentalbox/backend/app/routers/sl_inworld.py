"""Second Life In-World Rental Box & Access Controller endpoints."""
from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import BoxDeployCommand, Lease, ObjectReturnTask, PaymentLedger, RentalUnit
from ..schemas import (
    CloneSpecItem,
    CoTenantItem,
    SlBoxStateOut,
    SlCoTenantRequest,
    SlExtraPrimQuoteRequest,
    SlDeployPollResponse,
    SlExtraPrimQuoteResponse,
    SlHeartbeatRequest,
    SlPaymentRequest,
    SlPendingReturnItem,
    SlPrimReportRequest,
    SlPrimReportResponse,
    SlPrimUnitAlert,
    SlReinviteRequest,
)
from ..security import verify_sl_signature
from ..services.group_bot import dispatch_group_action, set_lease_members_role
from .leases import sweep_expired_leases
from .units import _ensure_utc

router = APIRouter(prefix="/api/v1/sl", tags=["sl-inworld"])


def _format_remaining(seconds: int) -> str:
    if seconds <= 0:
        return "EXPIRED"
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days > 0:
        return f"{days}d {hours}h"
    return f"{hours}h {mins}m"


def _build_box_state(db: Session, unit: RentalUnit, message: str = "") -> SlBoxStateOut:
    now = datetime.now(timezone.utc)
    lease = (
        db.query(Lease)
        .filter(Lease.unit_id == unit.id, Lease.status.in_(["active", "grace_period"]))
        .order_by(Lease.id.desc())
        .first()
    )
    quick_buttons = [unit.price_per_week, unit.price_per_week * 2, unit.price_per_week * 4]

    if unit.status == "maintenance":
        return SlBoxStateOut(
            unit_code=unit.unit_code,
            unit_name=unit.name,
            status="maintenance",
            price_per_week=unit.price_per_week,
            prim_allowance=unit.prim_allowance,
            quick_pay_buttons=quick_buttons,
            hover_text=f"[{unit.unit_code}] {unit.name}\nMAINTENANCE - NOT FOR RENT",
            hover_color=[0.7, 0.7, 0.7],
            slurl=unit.slurl or "",
            message=message,
        )

    if not lease:
        return SlBoxStateOut(
            unit_code=unit.unit_code,
            unit_name=unit.name,
            status="vacant",
            price_per_week=unit.price_per_week,
            prim_allowance=unit.prim_allowance,
            quick_pay_buttons=quick_buttons,
            hover_text=(
                f"FOR RENT: {unit.name} ({unit.unit_code})\n"
                f"L${unit.price_per_week} / week · {unit.prim_allowance} Prims\n"
                f"Pay this box to rent instantly!"
            ),
            hover_color=[0.18, 0.92, 0.42],  # Green
            slurl=unit.slurl or "",
            message=message,
        )

    exp = _ensure_utc(lease.expires_at)
    remaining = max(0, int((exp - now).total_seconds()))
    try:
        co_list = [CoTenantItem(**item) for item in json.loads(lease.co_tenants_json or "[]")]
    except Exception:
        co_list = []

    if lease.status == "grace_period":
        hover = (
            f"RENT OVERDUE (GRACE PERIOD): {unit.name}\n"
            f"Tenant: {lease.tenant_name}\n"
            f"Please pay L${unit.price_per_week}/wk to renew!"
        )
        color = [1.0, 0.55, 0.1]  # Orange
    else:
        hover = (
            f"RENTED: {unit.name} ({unit.unit_code})\n"
            f"Tenant: {lease.tenant_name}\n"
            f"Time Left: {_format_remaining(remaining)} · {unit.prim_allowance + lease.extra_prims} Prims"
        )
        color = [0.25, 0.75, 1.0]  # Cyan/Blue

    return SlBoxStateOut(
        unit_code=unit.unit_code,
        unit_name=unit.name,
        status=lease.status if lease.status == "grace_period" else "occupied",
        price_per_week=unit.price_per_week,
        prim_allowance=unit.prim_allowance + lease.extra_prims,
        quick_pay_buttons=quick_buttons,
        tenant_uuid=lease.tenant_uuid,
        tenant_name=lease.tenant_name,
        co_tenants=co_list,
        expires_at=exp,
        remaining_seconds=remaining,
        hover_text=hover,
        hover_color=color,
        slurl=unit.slurl or "",
        message=message,
    )


@router.post("/heartbeat", response_model=SlBoxStateOut)
def sl_box_heartbeat(
    body: SlHeartbeatRequest,
    db: Session = Depends(get_db),
) -> SlBoxStateOut:
    verify_sl_signature(body.timestamp, body.signature, body.unit_code, body.object_key)
    sweep_expired_leases(db)

    unit = db.query(RentalUnit).filter(RentalUnit.unit_code == body.unit_code).one_or_none()
    if not unit:
        raise HTTPException(status_code=404, detail=f"Unknown unit_code: {body.unit_code}")

    if body.object_key:
        unit.box_object_key = body.object_key
    if body.region_name:
        unit.region_name = body.region_name
    if body.parcel_uuid:
        unit.parcel_uuid = body.parcel_uuid
    if body.position:
        unit.box_position = body.position
    if body.http_url:
        unit.box_http_url = body.http_url
    unit.box_last_seen_at = datetime.now(timezone.utc)

    db.commit()
    db.refresh(unit)
    return _build_box_state(db, unit, message="heartbeat_ok")


@router.post("/payment", response_model=SlBoxStateOut)
def sl_box_payment(
    body: SlPaymentRequest,
    db: Session = Depends(get_db),
) -> SlBoxStateOut:
    verify_sl_signature(
        body.timestamp,
        body.signature,
        body.unit_code,
        body.tx_id,
        body.payer_uuid,
        body.amount_linden,
    )
    sweep_expired_leases(db)

    unit = db.query(RentalUnit).filter(RentalUnit.unit_code == body.unit_code).one_or_none()
    if not unit:
        raise HTTPException(status_code=404, detail=f"Unknown unit_code: {body.unit_code}")
    if unit.status == "maintenance":
        raise HTTPException(status_code=409, detail="Unit is under maintenance")

    # Idempotency check: prevent double crediting on LSL HTTP retry
    existing_tx = db.query(PaymentLedger).filter(PaymentLedger.tx_id == body.tx_id).one_or_none()
    if existing_tx:
        return _build_box_state(db, unit, message="duplicate_tx_ignored")

    weeks_added = body.amount_linden / float(unit.price_per_week)

    now = datetime.now(timezone.utc)
    active_lease = (
        db.query(Lease)
        .filter(Lease.unit_id == unit.id, Lease.status.in_(["active", "grace_period"]))
        .order_by(Lease.id.desc())
        .first()
    )

    if active_lease is not None:
        try:
            co_uuids = {item["uuid"] for item in json.loads(active_lease.co_tenants_json or "[]")}
        except Exception:
            co_uuids = set()
        if body.payer_uuid != active_lease.tenant_uuid and body.payer_uuid not in co_uuids:
            raise HTTPException(
                status_code=409,
                detail="Unit is already rented by another tenant",
            )

        # Check if this payment fulfills a pending Extra Prims quote (tenant or co-tenant)
        pending_valid = (
            active_lease.pending_extra_prims > 0
            and active_lease.pending_extra_cost_linden == body.amount_linden
            and active_lease.pending_extra_expires_at is not None
            and _ensure_utc(active_lease.pending_extra_expires_at) >= now
        )
        if pending_valid:
            added_prims = active_lease.pending_extra_prims
            active_lease.extra_prims += added_prims
            active_lease.pending_extra_prims = 0
            active_lease.pending_extra_cost_linden = 0
            active_lease.pending_extra_expires_at = None
            active_lease.total_paid_linden += body.amount_linden
            effective_limit = unit.prim_allowance + active_lease.extra_prims

            # If they were restricted for over-prims and now within limit, restore role immediately
            if unit.prim_over_limit and unit.current_prim_usage <= effective_limit:
                unit.prim_over_limit = False
                unit.prim_over_limit_since = None
                set_lease_members_role(db, unit, active_lease, restrict=False)

            msg = f"Added +{added_prims} extra prims (New limit: {effective_limit} Prims)"
            db.add(
                PaymentLedger(
                    tx_id=body.tx_id,
                    unit_id=unit.id,
                    lease_id=active_lease.id,
                    payer_uuid=body.payer_uuid,
                    payer_name=body.payer_name,
                    amount_linden=body.amount_linden,
                    weeks_added=0.0,
                    source="sl_extra_prims",
                    note=msg,
                )
            )
            db.commit()
            db.refresh(unit)
            return _build_box_state(db, unit, message=msg)

        if weeks_added < (unit.min_weeks - 1e-6):
            raise HTTPException(
                status_code=400,
                detail=f"Minimum payment is L${unit.price_per_week * unit.min_weeks} ({unit.min_weeks} week)",
            )

        base_time = max(now, _ensure_utc(active_lease.expires_at))
        new_expiry = base_time + timedelta(days=weeks_added * 7.0)
        max_expiry = now + timedelta(days=unit.max_weeks * 7.0)
        if new_expiry > max_expiry:
            raise HTTPException(
                status_code=400,
                detail=f"Exceeds maximum rental duration of {unit.max_weeks} weeks",
            )
        active_lease.expires_at = new_expiry
        active_lease.status = "active"
        active_lease.total_paid_linden += body.amount_linden
        lease = active_lease
        msg = f"Renewed for {weeks_added:.2f} weeks"
    else:
        if weeks_added < (unit.min_weeks - 1e-6):
            raise HTTPException(
                status_code=400,
                detail=f"Minimum payment is L${unit.price_per_week * unit.min_weeks} ({unit.min_weeks} week)",
            )
        if weeks_added > unit.max_weeks + 1e-6:
            raise HTTPException(
                status_code=400,
                detail=f"Exceeds maximum rental duration of {unit.max_weeks} weeks",
            )
        lease = Lease(
            unit_id=unit.id,
            tenant_uuid=body.payer_uuid,
            tenant_name=body.payer_name,
            status="active",
            started_at=now,
            expires_at=now + timedelta(days=weeks_added * 7.0),
            total_paid_linden=body.amount_linden,
        )
        db.add(lease)
        db.flush()
        dispatch_group_action(db, unit, lease, "invite", body.payer_uuid, body.payer_name)
        msg = f"Rented for {weeks_added:.2f} weeks (Group invite sent)"

    unit.status = "occupied"
    unit.box_last_seen_at = now
    db.add(
        PaymentLedger(
            tx_id=body.tx_id,
            unit_id=unit.id,
            lease_id=lease.id,
            payer_uuid=body.payer_uuid,
            payer_name=body.payer_name,
            amount_linden=body.amount_linden,
            weeks_added=round(weeks_added, 4),
            source="sl_rental_box",
            note=msg,
        )
    )
    db.commit()
    db.refresh(unit)
    return _build_box_state(db, unit, message=msg)


@router.post("/co-tenant", response_model=SlBoxStateOut)
def sl_manage_co_tenant(
    body: SlCoTenantRequest,
    db: Session = Depends(get_db),
) -> SlBoxStateOut:
    verify_sl_signature(
        body.timestamp,
        body.signature,
        body.unit_code,
        body.actor_uuid,
        body.action,
        body.target_uuid,
    )
    unit = db.query(RentalUnit).filter(RentalUnit.unit_code == body.unit_code).one_or_none()
    if not unit:
        raise HTTPException(status_code=404, detail="Rental unit not found")
    lease = (
        db.query(Lease)
        .filter(Lease.unit_id == unit.id, Lease.status.in_(["active", "grace_period"]))
        .order_by(Lease.id.desc())
        .first()
    )
    if not lease or lease.tenant_uuid != body.actor_uuid:
        raise HTTPException(status_code=403, detail="Only the primary tenant can manage co-tenants")

    co_list = json.loads(lease.co_tenants_json or "[]")
    target_uid = body.target_uuid.strip()
    target_name = body.target_name.strip() or target_uid

    if body.action == "add":
        if target_uid == lease.tenant_uuid:
            raise HTTPException(status_code=400, detail="Primary tenant is already in the lease")
        if all(item["uuid"] != target_uid for item in co_list):
            if len(co_list) >= unit.max_co_tenants:
                raise HTTPException(
                    status_code=400,
                    detail=f"Friend limit reached (max {unit.max_co_tenants})",
                )
            co_list.append({"uuid": target_uid, "name": target_name})
        dispatch_group_action(db, unit, lease, "invite", target_uid, target_name)
        msg = f"Added friend {target_name} & sent Group invite"
    else:
        co_list = [item for item in co_list if item["uuid"] != target_uid]
        dispatch_group_action(db, unit, lease, "eject", target_uid, target_name)
        msg = f"Removed friend {target_uid} & ejected from Group"

    lease.co_tenants_json = json.dumps(co_list)
    db.commit()
    return _build_box_state(db, unit, message=msg)


@router.post("/reinvite", response_model=SlBoxStateOut)
def sl_reinvite_group(
    body: SlReinviteRequest,
    db: Session = Depends(get_db),
) -> SlBoxStateOut:
    verify_sl_signature(body.timestamp, body.signature, body.unit_code, body.actor_uuid, "reinvite")
    sweep_expired_leases(db)
    unit = db.query(RentalUnit).filter(RentalUnit.unit_code == body.unit_code).one_or_none()
    if not unit:
        raise HTTPException(status_code=404, detail="Rental unit not found")
    lease = (
        db.query(Lease)
        .filter(Lease.unit_id == unit.id, Lease.status.in_(["active", "grace_period"]))
        .order_by(Lease.id.desc())
        .first()
    )
    if not lease:
        raise HTTPException(status_code=404, detail="No active lease for this unit")
    co_list = json.loads(lease.co_tenants_json or "[]")
    co_map = {item["uuid"]: item.get("name") or item["uuid"] for item in co_list}
    if body.actor_uuid == lease.tenant_uuid:
        actor_name = lease.tenant_name
    elif body.actor_uuid in co_map:
        actor_name = co_map[body.actor_uuid]
    else:
        raise HTTPException(status_code=403, detail="Only the active tenant or invited friends can request a group invite")

    dispatch_group_action(db, unit, lease, "invite", body.actor_uuid, actor_name)
    db.commit()
    return _build_box_state(db, unit, message="Group invite re-sent")


@router.get("/access-list")
def sl_access_list(
    unit_code: str = Query(...),
    timestamp: int = Query(...),
    signature: str = Query(...),
    db: Session = Depends(get_db),
) -> dict:
    verify_sl_signature(timestamp, signature, unit_code, "access")
    sweep_expired_leases(db)
    unit = db.query(RentalUnit).filter(RentalUnit.unit_code == unit_code).one_or_none()
    if not unit:
        raise HTTPException(status_code=404, detail="Rental unit not found")
    lease = (
        db.query(Lease)
        .filter(Lease.unit_id == unit.id, Lease.status.in_(["active", "grace_period"]))
        .order_by(Lease.id.desc())
        .first()
    )
    allowed: list[str] = []
    if lease:
        allowed.append(lease.tenant_uuid)
        for item in json.loads(lease.co_tenants_json or "[]"):
            allowed.append(item["uuid"])
    return {
        "unit_code": unit.unit_code,
        "status": unit.status,
        "allowed_uuids": allowed,
    }


@router.post("/extra-prims/quote", response_model=SlExtraPrimQuoteResponse)
def sl_extra_prims_quote(
    body: SlExtraPrimQuoteRequest,
    db: Session = Depends(get_db),
) -> SlExtraPrimQuoteResponse:
    """Calculate prorated L$ cost (accurate to the hour) for extra prims requested by tenant or co-tenant."""
    verify_sl_signature(
        body.timestamp,
        body.signature,
        body.unit_code,
        body.actor_uuid,
        body.extra_prims,
        "extra_prims",
    )
    sweep_expired_leases(db)

    unit = db.query(RentalUnit).filter(RentalUnit.unit_code == body.unit_code).one_or_none()
    if not unit:
        raise HTTPException(status_code=404, detail="Rental unit not found")
    if unit.extra_prim_price_per_week <= 0:
        raise HTTPException(status_code=400, detail="Extra prims are not enabled for this unit")

    lease = (
        db.query(Lease)
        .filter(Lease.unit_id == unit.id, Lease.status.in_(["active", "grace_period"]))
        .order_by(Lease.id.desc())
        .first()
    )
    if not lease:
        raise HTTPException(status_code=404, detail="No active lease for this unit")

    co_uuids = {item["uuid"] for item in json.loads(lease.co_tenants_json or "[]")}
    if body.actor_uuid != lease.tenant_uuid and body.actor_uuid not in co_uuids:
        raise HTTPException(status_code=403, detail="Only the tenant or co-tenants can purchase extra prims")

    if lease.extra_prims + body.extra_prims > unit.max_extra_prims:
        raise HTTPException(
            status_code=400,
            detail=f"Exceeds max extra prims limit ({unit.max_extra_prims})",
        )

    now = datetime.now(timezone.utc)
    remaining_seconds = max(0, int((_ensure_utc(lease.expires_at) - now).total_seconds()))
    remaining_hours = max(1, math.ceil(remaining_seconds / 3600.0))
    cost_linden = max(1, math.ceil(body.extra_prims * unit.extra_prim_price_per_week * (remaining_hours / 168.0)))

    lease.pending_extra_prims = body.extra_prims
    lease.pending_extra_cost_linden = cost_linden
    lease.pending_extra_expires_at = now + timedelta(minutes=15)
    db.commit()

    new_total = unit.prim_allowance + lease.extra_prims + body.extra_prims
    return SlExtraPrimQuoteResponse(
        ok=True,
        unit_code=unit.unit_code,
        extra_prims=body.extra_prims,
        current_extra_prims=lease.extra_prims,
        new_total_allowance=new_total,
        remaining_hours=remaining_hours,
        price_per_prim_week=unit.extra_prim_price_per_week,
        cost_linden=cost_linden,
        expires_in_seconds=900,
        message=f"Pay L${cost_linden} within 15 min for +{body.extra_prims} prims ({remaining_hours}h left)",
    )


@router.post("/prim-report", response_model=SlPrimReportResponse)
def sl_prim_report(
    body: SlPrimReportRequest,
    db: Session = Depends(get_db),
) -> SlPrimReportResponse:
    """Receive parcel prim usage by owner UUID from in-world Prim Counter.
    - Sums primary tenant + co-tenants prims vs (prim_allowance + lease.extra_prims).
    - Over limit -> Group Bot moves them to No-Rez role.
    - Over limit >= prim_return_grace_hours (default 24h) -> returns return_targets prioritizing
      friends (co-tenants) first until excess prims are covered; only includes primary tenant if needed.
    - Back within limit -> Group Bot restores normal Tenant role.
    """
    parcel_key = body.parcel_uuid.strip()
    verify_sl_signature(body.timestamp, body.signature, parcel_key, "prim_report")
    sweep_expired_leases(db)

    now = datetime.now(timezone.utc)
    usage_norm = {k.strip().lower(): max(0, int(v)) for k, v in body.usage_by_owner.items()}

    all_units = db.query(RentalUnit).all()
    matched_units: list[RentalUnit] = []
    for u in all_units:
        u_parcel = (u.parcel_uuid or "").strip().lower()
        u_region = (u.region_name or "").strip().lower()
        if parcel_key and u_parcel:
            if u_parcel == parcel_key.lower():
                matched_units.append(u)
        elif body.region_name.strip() and u_region:
            if u_region == body.region_name.strip().lower():
                matched_units.append(u)

    alerts: list[SlPrimUnitAlert] = []
    over_count = 0

    for unit in matched_units:
        lease = (
            db.query(Lease)
            .filter(Lease.unit_id == unit.id, Lease.status.in_(["active", "grace_period"]))
            .order_by(Lease.id.desc())
            .first()
        )
        unit.prim_last_checked_at = now
        if not lease:
            unit.current_prim_usage = 0
            unit.prim_over_limit = False
            unit.prim_over_limit_since = None
            continue

        friend_uuids: list[str] = []
        try:
            for item in json.loads(lease.co_tenants_json or "[]"):
                uid = (item.get("uuid") or "").strip()
                if uid and uid != lease.tenant_uuid and uid not in friend_uuids:
                    friend_uuids.append(uid)
        except Exception:
            pass

        member_uuids = [lease.tenant_uuid, *friend_uuids]
        total_prims = sum(usage_norm.get(uid.lower(), 0) for uid in member_uuids)
        effective_allowance = unit.prim_allowance + lease.extra_prims
        unit.current_prim_usage = total_prims

        is_over = total_prims > effective_allowance
        if is_over:
            over_count += 1

        role_changed = False
        action = "unchanged"
        over_hours = 0.0
        return_targets: list[str] = []

        if is_over:
            if not unit.prim_over_limit:
                unit.prim_over_limit = True
                unit.prim_over_limit_since = now
                set_lease_members_role(db, unit, lease, restrict=True)
                role_changed = True
                action = "restricted"
            else:
                if unit.prim_over_limit_since is None:
                    unit.prim_over_limit_since = now
                over_hours = round(
                    max(0.0, (now - _ensure_utc(unit.prim_over_limit_since)).total_seconds() / 3600.0),
                    2,
                )
                if over_hours >= float(unit.prim_return_grace_hours):
                    # Prioritize returning friends' objects first until excess is covered
                    excess = total_prims - effective_allowance
                    reclaimed = 0
                    friends_with_prims = sorted(
                        [(uid, usage_norm.get(uid.lower(), 0)) for uid in friend_uuids if usage_norm.get(uid.lower(), 0) > 0],
                        key=lambda x: x[1],
                        reverse=True,
                    )
                    for uid, p_cnt in friends_with_prims:
                        return_targets.append(uid)
                        reclaimed += p_cnt
                        if reclaimed >= excess:
                            break
                    # Only include primary tenant if friends' objects are not enough
                    if reclaimed < excess and usage_norm.get(lease.tenant_uuid.lower(), 0) > 0:
                        return_targets.append(lease.tenant_uuid)
                    if return_targets:
                        action = "return_objects"
        elif unit.prim_over_limit:
            unit.prim_over_limit = False
            unit.prim_over_limit_since = None
            set_lease_members_role(db, unit, lease, restrict=False)
            role_changed = True
            action = "restored"

        if is_over or role_changed:
            alerts.append(
                SlPrimUnitAlert(
                    unit_code=unit.unit_code,
                    tenant_uuid=lease.tenant_uuid,
                    tenant_name=lease.tenant_name,
                    affected_uuids=member_uuids,
                    used_prims=total_prims,
                    prim_allowance=effective_allowance,
                    over_limit=is_over,
                    role_changed=role_changed,
                    action=action,
                    over_limit_hours=over_hours,
                    return_targets=return_targets,
                )
            )

    # Dispatch any pending immediate return tasks (e.g. lease_expired / lease_terminated) for this parcel
    pending_items: list[SlPendingReturnItem] = []
    pending_rows = (
        db.query(ObjectReturnTask)
        .filter(ObjectReturnTask.status == "pending")
        .order_by(ObjectReturnTask.id.asc())
        .all()
    )
    req_p = parcel_key.lower()
    req_r = body.region_name.strip().lower()
    for rt in pending_rows:
        rt_p = (rt.parcel_uuid or "").strip().lower()
        rt_r = (rt.region_name or "").strip().lower()
        matches_parcel = False
        if req_p and rt_p:
            matches_parcel = (req_p == rt_p)
        elif req_r and rt_r:
            matches_parcel = (req_r == rt_r)
        if not matches_parcel:
            continue

        rt.status = "dispatched"
        rt.executed_at = now
        rt.note = f"Dispatched to Prim Counter on {body.region_name or parcel_key}"
        pending_items.append(
            SlPendingReturnItem(
                task_id=rt.id,
                unit_code=rt.unit_code,
                target_uuid=rt.target_uuid,
                target_name=rt.target_name,
                reason=rt.reason,
            )
        )

    db.commit()
    return SlPrimReportResponse(
        ok=True,
        checked_units=len(matched_units),
        over_limit_units=over_count,
        alerts=alerts,
        pending_returns=pending_items,
    )


@router.get("/deploy-commands", response_model=SlDeployPollResponse)
def sl_poll_deploy_commands(
    unit_code: str = Query(...),
    target_type: str = Query(default="rental_box"),
    timestamp: int = Query(...),
    signature: str = Query(...),
    db: Session = Depends(get_db),
) -> SlDeployPollResponse:
    """Polled by Master Rental Box or Master Skybox Hub / Rezzer to fetch vertical self-replication jobs."""
    clean_code = unit_code.strip()
    clean_type = target_type.strip().lower()
    verify_sl_signature(timestamp, signature, clean_code, clean_type, "deploy")

    cmd = (
        db.query(BoxDeployCommand)
        .filter(
            BoxDeployCommand.master_unit_code == clean_code,
            BoxDeployCommand.target_type == clean_type,
            BoxDeployCommand.status == "pending",
        )
        .order_by(BoxDeployCommand.id.asc())
        .first()
    )
    if not cmd:
        return SlDeployPollResponse(ok=True, has_job=False)

    try:
        clones = [CloneSpecItem(**c) for c in json.loads(cmd.clones_json or "[]")]
    except Exception:
        clones = []

    cmd.status = "dispatched"
    cmd.dispatched_at = datetime.now(timezone.utc)
    db.commit()

    master_unit = db.query(RentalUnit).filter(RentalUnit.unit_code == cmd.master_unit_code).one_or_none()
    return SlDeployPollResponse(
        ok=True,
        has_job=True,
        command_id=cmd.id,
        master_unit_code=cmd.master_unit_code,
        master_name=master_unit.name if master_unit else cmd.master_unit_code,
        target_type=cmd.target_type,
        height_step=cmd.height_step,
        clones=clones,
    )
