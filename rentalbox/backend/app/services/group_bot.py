"""Second Life Group Bot adapter (PikkuBot / SmartBots / Corrade / Webhook / Mock)."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from sqlalchemy.orm import Session
import httpx

from ..config import (
    DEFAULT_GROUP_UUID,
    DEFAULT_NO_REZ_ROLE_UUID,
    DEFAULT_ROLE_UUID,
    GROUP_BOT_API_KEY,
    GROUP_BOT_ENDPOINT,
    GROUP_BOT_NAME,
    GROUP_BOT_PROVIDER,
    GROUP_BOT_SECRET,
)
from ..models import GroupBotConfig, GroupBotTask, Lease, RentalUnit


def get_or_init_bot_config(db: Session) -> GroupBotConfig:
    cfg = db.query(GroupBotConfig).filter(GroupBotConfig.id == 1).one_or_none()
    if cfg is None:
        cfg = GroupBotConfig(
            id=1,
            enabled=True,
            provider=GROUP_BOT_PROVIDER,
            endpoint_url=GROUP_BOT_ENDPOINT,
            bot_name=GROUP_BOT_NAME,
            api_key=GROUP_BOT_API_KEY,
            bot_secret=GROUP_BOT_SECRET,
            default_group_uuid=DEFAULT_GROUP_UUID,
            default_role_uuid=DEFAULT_ROLE_UUID,
            default_no_rez_role_uuid=DEFAULT_NO_REZ_ROLE_UUID,
        )
        db.add(cfg)
        db.commit()
        db.refresh(cfg)
    return cfg


def resolve_unit_no_rez_role(unit: RentalUnit | None, cfg: GroupBotConfig) -> str:
    return ((unit.no_rez_role_uuid if unit else "") or cfg.default_no_rez_role_uuid or "").strip()


def resolve_unit_group(unit: RentalUnit | None, cfg: GroupBotConfig) -> tuple[str, str]:
    group_uuid = ((unit.group_uuid if unit else "") or cfg.default_group_uuid or "").strip()
    role_uuid = ((unit.group_role_uuid if unit else "") or cfg.default_role_uuid or "").strip()
    return group_uuid, role_uuid


def has_other_active_lease_in_group(
    db: Session,
    avatar_uuid: str,
    group_uuid: str,
    exclude_lease_id: int | None = None,
) -> bool:
    """Prevent ejecting an avatar who still has another active lease sharing the same SL group."""
    if not group_uuid:
        return False
    cfg = get_or_init_bot_config(db)
    active_leases = db.query(Lease).filter(Lease.status.in_(["active", "grace_period"])).all()
    for lease in active_leases:
        if exclude_lease_id is not None and lease.id == exclude_lease_id:
            continue
        unit = db.query(RentalUnit).filter(RentalUnit.id == lease.unit_id).one_or_none()
        u_group, _ = resolve_unit_group(unit, cfg)
        if u_group.lower() != group_uuid.lower():
            continue
        if lease.tenant_uuid == avatar_uuid:
            return True
        try:
            for item in json.loads(lease.co_tenants_json or "[]"):
                if item.get("uuid") == avatar_uuid:
                    return True
        except Exception:
            pass
    return False


def _execute_provider_call(cfg: GroupBotConfig, task: GroupBotTask) -> tuple[str, str]:
    provider = (cfg.provider or "mock").lower()
    if not cfg.enabled:
        return "skipped", "Group bot is disabled in configuration"

    if provider == "mock":
        return "sent", f"[mock] {task.action} avatar={task.avatar_uuid} group={task.group_uuid}"

    if not cfg.endpoint_url:
        return "failed", f"Missing endpoint_url for provider '{provider}'"

    try:
        with httpx.Client(timeout=12.0) as client:
            if provider == "pikkubot":
                # PikkuBot HTTP API (GET/POST form parameters)
                params = {
                    "secret": cfg.bot_secret,
                    "botname": cfg.bot_name,
                    "action": "invite" if task.action == "invite" else ("eject" if task.action == "eject" else "setrole"),
                    "group": task.group_uuid,
                    "avatar": task.avatar_uuid,
                }
                if task.action in {"invite", "restrict_role", "restore_role"} and task.role_uuid:
                    params["role"] = task.role_uuid
                resp = client.post(cfg.endpoint_url, data=params)
            elif provider == "smartbots":
                # SmartBots HTTP API
                payload = {
                    "action": "invite" if task.action == "invite" else ("eject" if task.action == "eject" else "set_role"),
                    "apikey": cfg.api_key,
                    "secret": cfg.bot_secret,
                    "bot": cfg.bot_name,
                    "group": task.group_uuid,
                    "avatar": task.avatar_uuid,
                }
                if task.action in {"invite", "restrict_role", "restore_role"} and task.role_uuid:
                    payload["role"] = task.role_uuid
                resp = client.post(cfg.endpoint_url, data=payload)
            elif provider == "corrade":
                # Corrade HTTP POST API
                payload = {
                    "command": "invite" if task.action == "invite" else ("eject" if task.action == "eject" else "addtorole"),
                    "group": task.group_uuid,
                    "password": cfg.bot_secret,
                    "agent": task.avatar_uuid,
                }
                if task.action in {"invite", "restrict_role", "restore_role"} and task.role_uuid:
                    payload["role"] = task.role_uuid
                resp = client.post(cfg.endpoint_url, data=payload)
            else:
                # Generic JSON webhook
                headers = {}
                if cfg.api_key:
                    headers["Authorization"] = f"Bearer {cfg.api_key}"
                if cfg.bot_secret:
                    headers["X-Group-Bot-Secret"] = cfg.bot_secret
                resp = client.post(
                    cfg.endpoint_url,
                    headers=headers,
                    json={
                        "action": task.action,
                        "bot_name": cfg.bot_name,
                        "group_uuid": task.group_uuid,
                        "role_uuid": task.role_uuid,
                        "avatar_uuid": task.avatar_uuid,
                        "avatar_name": task.avatar_name,
                        "unit_id": task.unit_id,
                        "lease_id": task.lease_id,
                    },
                )
        body_snippet = resp.text[:400]
        if 200 <= resp.status_code < 300:
            return "sent", f"HTTP {resp.status_code}: {body_snippet}"
        return "failed", f"HTTP {resp.status_code}: {body_snippet}"
    except Exception as exc:
        return "failed", f"Network error: {exc}"


def dispatch_group_action(
    db: Session,
    unit: RentalUnit | None,
    lease: Lease | None,
    action: str,
    avatar_uuid: str,
    avatar_name: str = "",
    group_uuid_override: str = "",
    role_uuid_override: str = "",
) -> GroupBotTask:
    cfg = get_or_init_bot_config(db)
    group_uuid, role_uuid = resolve_unit_group(unit, cfg)
    if group_uuid_override.strip():
        group_uuid = group_uuid_override.strip()
    if role_uuid_override.strip():
        role_uuid = role_uuid_override.strip()

    task = GroupBotTask(
        unit_id=unit.id if unit else None,
        lease_id=lease.id if lease else None,
        action=action,
        avatar_uuid=avatar_uuid,
        avatar_name=avatar_name or avatar_uuid,
        group_uuid=group_uuid,
        role_uuid=role_uuid,
        provider=cfg.provider,
        status="pending",
        attempts=0,
    )
    db.add(task)
    db.flush()

    if not group_uuid:
        task.status = "skipped"
        task.response_text = "No group_uuid configured on unit or default group bot config"
        task.executed_at = datetime.now(timezone.utc)
        return task

    if action == "eject" and has_other_active_lease_in_group(
        db, avatar_uuid, group_uuid, exclude_lease_id=lease.id if lease else None
    ):
        task.status = "skipped"
        task.response_text = "Avatar still holds another active lease in this group; eject skipped"
        task.executed_at = datetime.now(timezone.utc)
        return task

    task.attempts += 1
    status, resp_text = _execute_provider_call(cfg, task)
    task.status = status
    task.response_text = resp_text
    task.executed_at = datetime.now(timezone.utc)
    return task


def eject_all_lease_members(db: Session, unit: RentalUnit, lease: Lease) -> list[GroupBotTask]:
    """Eject the primary tenant AND all invited friends (co-tenants) together upon lease end."""
    tasks: list[GroupBotTask] = []
    seen: set[str] = set()

    # 1. Primary tenant
    if lease.tenant_uuid:
        seen.add(lease.tenant_uuid)
        tasks.append(
            dispatch_group_action(
                db, unit, lease, "eject", lease.tenant_uuid, lease.tenant_name
            )
        )

    # 2. All invited friends / co-tenants
    try:
        co_list = json.loads(lease.co_tenants_json or "[]")
    except Exception:
        co_list = []
    for item in co_list:
        uid = (item.get("uuid") or "").strip()
        if uid and uid not in seen:
            seen.add(uid)
            tasks.append(
                dispatch_group_action(
                    db, unit, lease, "eject", uid, item.get("name") or uid
                )
            )
    return tasks


def retry_group_task(db: Session, task: GroupBotTask) -> GroupBotTask:
    cfg = get_or_init_bot_config(db)
    task.provider = cfg.provider
    task.attempts += 1
    status, resp_text = _execute_provider_call(cfg, task)
    task.status = status
    task.response_text = resp_text
    task.executed_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(task)
    return task


def set_lease_members_role(
    db: Session,
    unit: RentalUnit,
    lease: Lease,
    restrict: bool,
) -> list[GroupBotTask]:
    """Move primary tenant AND all invited friends to No-Rez role (restrict=True) or back to normal role (restrict=False)."""
    cfg = get_or_init_bot_config(db)
    group_uuid, normal_role = resolve_unit_group(unit, cfg)
    no_rez_role = resolve_unit_no_rez_role(unit, cfg)

    action = "restrict_role" if restrict else "restore_role"
    target_role = no_rez_role if restrict else normal_role

    tasks: list[GroupBotTask] = []
    seen: set[str] = set()

    if lease.tenant_uuid:
        seen.add(lease.tenant_uuid)
        tasks.append(
            dispatch_group_action(
                db, unit, lease, action, lease.tenant_uuid, lease.tenant_name,
                group_uuid_override=group_uuid,
                role_uuid_override=target_role,
            )
        )

    try:
        co_list = json.loads(lease.co_tenants_json or "[]")
    except Exception:
        co_list = []
    for item in co_list:
        uid = (item.get("uuid") or "").strip()
        if uid and uid not in seen:
            seen.add(uid)
            tasks.append(
                dispatch_group_action(
                    db, unit, lease, action, uid, item.get("name") or uid,
                    group_uuid_override=group_uuid,
                    role_uuid_override=target_role,
                )
            )
    return tasks
