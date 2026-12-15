"""Admin API for configuring the SL Group Bot and inspecting/retrying invite & eject tasks."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import GroupBotTask, RentalUnit
from ..schemas import (
    GroupBotConfigOut,
    GroupBotConfigUpdate,
    GroupBotTaskOut,
    GroupBotTestInviteRequest,
)
from ..security import require_admin
from ..services.group_bot import (
    dispatch_group_action,
    get_or_init_bot_config,
    retry_group_task,
)
from .units import _ensure_utc

router = APIRouter(prefix="/api/v1/group-bot", tags=["group-bot"])


def _task_to_out(task: GroupBotTask, unit_map: dict[int, str]) -> GroupBotTaskOut:
    return GroupBotTaskOut(
        id=task.id,
        unit_id=task.unit_id,
        unit_code=unit_map.get(task.unit_id, "-") if task.unit_id else "-",
        lease_id=task.lease_id,
        action=task.action,
        avatar_uuid=task.avatar_uuid,
        avatar_name=task.avatar_name,
        group_uuid=task.group_uuid,
        role_uuid=task.role_uuid,
        provider=task.provider,
        status=task.status,
        response_text=task.response_text,
        attempts=task.attempts,
        created_at=_ensure_utc(task.created_at),
        executed_at=_ensure_utc(task.executed_at) if task.executed_at else None,
    )


@router.get("/config", response_model=GroupBotConfigOut)
def get_group_bot_config(
    _: str = Depends(require_admin),
    db: Session = Depends(get_db),
) -> GroupBotConfigOut:
    cfg = get_or_init_bot_config(db)
    return GroupBotConfigOut(
        enabled=cfg.enabled,
        provider=cfg.provider,
        endpoint_url=cfg.endpoint_url,
        bot_name=cfg.bot_name,
        has_api_key=bool(cfg.api_key),
        has_bot_secret=bool(cfg.bot_secret),
        default_group_uuid=cfg.default_group_uuid,
        default_role_uuid=cfg.default_role_uuid,
        default_no_rez_role_uuid=cfg.default_no_rez_role_uuid,
        updated_at=_ensure_utc(cfg.updated_at),
    )


@router.put("/config", response_model=GroupBotConfigOut)
def update_group_bot_config(
    body: GroupBotConfigUpdate,
    _: str = Depends(require_admin),
    db: Session = Depends(get_db),
) -> GroupBotConfigOut:
    cfg = get_or_init_bot_config(db)
    cfg.enabled = body.enabled
    cfg.provider = body.provider
    cfg.endpoint_url = body.endpoint_url.strip()
    cfg.bot_name = body.bot_name.strip()
    if body.api_key is not None and body.api_key != "":
        cfg.api_key = body.api_key.strip()
    if body.bot_secret is not None and body.bot_secret != "":
        cfg.bot_secret = body.bot_secret.strip()
    cfg.default_group_uuid = body.default_group_uuid.strip()
    cfg.default_role_uuid = body.default_role_uuid.strip()
    cfg.default_no_rez_role_uuid = body.default_no_rez_role_uuid.strip()
    db.commit()
    db.refresh(cfg)
    return GroupBotConfigOut(
        enabled=cfg.enabled,
        provider=cfg.provider,
        endpoint_url=cfg.endpoint_url,
        bot_name=cfg.bot_name,
        has_api_key=bool(cfg.api_key),
        has_bot_secret=bool(cfg.bot_secret),
        default_group_uuid=cfg.default_group_uuid,
        default_role_uuid=cfg.default_role_uuid,
        default_no_rez_role_uuid=cfg.default_no_rez_role_uuid,
        updated_at=_ensure_utc(cfg.updated_at),
    )


@router.get("/tasks", response_model=list[GroupBotTaskOut])
def list_group_bot_tasks(
    limit: int = 100,
    _: str = Depends(require_admin),
    db: Session = Depends(get_db),
) -> list[GroupBotTaskOut]:
    rows = db.query(GroupBotTask).order_by(GroupBotTask.id.desc()).limit(min(limit, 500)).all()
    unit_map = {u.id: u.unit_code for u in db.query(RentalUnit).all()}
    return [_task_to_out(r, unit_map) for r in rows]


@router.post("/tasks/{task_id}/retry", response_model=GroupBotTaskOut)
def retry_task(
    task_id: int,
    _: str = Depends(require_admin),
    db: Session = Depends(get_db),
) -> GroupBotTaskOut:
    task = db.query(GroupBotTask).filter(GroupBotTask.id == task_id).one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Group bot task not found")
    updated = retry_group_task(db, task)
    unit_map = {u.id: u.unit_code for u in db.query(RentalUnit).all()}
    return _task_to_out(updated, unit_map)


@router.post("/test-invite", response_model=GroupBotTaskOut)
def send_test_invite(
    body: GroupBotTestInviteRequest,
    _: str = Depends(require_admin),
    db: Session = Depends(get_db),
) -> GroupBotTaskOut:
    task = dispatch_group_action(
        db=db,
        unit=None,
        lease=None,
        action="invite",
        avatar_uuid=body.avatar_uuid.strip(),
        avatar_name=body.avatar_name.strip() or body.avatar_uuid.strip(),
        group_uuid_override=body.group_uuid,
        role_uuid_override=body.role_uuid,
    )
    db.commit()
    db.refresh(task)
    return _task_to_out(task, {})
