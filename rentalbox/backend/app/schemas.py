"""Pydantic schemas for Admin API, Group Bot API, and SL In-World Rental Box API."""
from __future__ import annotations

from datetime import datetime
from typing import Literal
from pydantic import BaseModel, Field


class CoTenantItem(BaseModel):
    uuid: str = Field(min_length=1, max_length=64)
    name: str = Field(default="", max_length=128)


class RentalUnitCreate(BaseModel):
    unit_code: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    name: str = Field(min_length=1, max_length=160)
    region_name: str = Field(default="", max_length=128)
    parcel_name: str = Field(default="", max_length=128)
    parcel_uuid: str = Field(default="", max_length=64)
    slurl: str = Field(default="", max_length=256)
    prim_allowance: int = Field(default=150, ge=1, le=50000)
    price_per_week: int = Field(default=250, ge=1, le=1000000)
    min_weeks: int = Field(default=1, ge=1, le=52)
    max_weeks: int = Field(default=12, ge=1, le=104)
    grace_hours: int = Field(default=24, ge=0, le=720)
    group_uuid: str = Field(default="", max_length=64)
    group_role_uuid: str = Field(default="", max_length=64)
    no_rez_role_uuid: str = Field(default="", max_length=64)
    max_co_tenants: int = Field(default=5, ge=0, le=50)
    extra_prim_price_per_week: float = Field(default=1.0, ge=0.0, le=1000.0)
    max_extra_prims: int = Field(default=500, ge=0, le=50000)
    prim_return_grace_hours: int = Field(default=24, ge=1, le=720)


class RentalUnitUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=160)
    region_name: str | None = Field(default=None, max_length=128)
    parcel_name: str | None = Field(default=None, max_length=128)
    parcel_uuid: str | None = Field(default=None, max_length=64)
    slurl: str | None = Field(default=None, max_length=256)
    prim_allowance: int | None = Field(default=None, ge=1, le=50000)
    price_per_week: int | None = Field(default=None, ge=1, le=1000000)
    min_weeks: int | None = Field(default=None, ge=1, le=52)
    max_weeks: int | None = Field(default=None, ge=1, le=104)
    grace_hours: int | None = Field(default=None, ge=0, le=720)
    group_uuid: str | None = Field(default=None, max_length=64)
    group_role_uuid: str | None = Field(default=None, max_length=64)
    no_rez_role_uuid: str | None = Field(default=None, max_length=64)
    max_co_tenants: int | None = Field(default=None, ge=0, le=50)
    extra_prim_price_per_week: float | None = Field(default=None, ge=0.0, le=1000.0)
    max_extra_prims: int | None = Field(default=None, ge=0, le=50000)
    prim_return_grace_hours: int | None = Field(default=None, ge=1, le=720)
    status: Literal["vacant", "occupied", "grace_period", "maintenance"] | None = None


class LeaseSummaryOut(BaseModel):
    id: int
    unit_id: int
    unit_code: str
    unit_name: str
    tenant_uuid: str
    tenant_name: str
    co_tenants: list[CoTenantItem]
    status: str
    started_at: datetime
    expires_at: datetime
    remaining_seconds: int
    total_paid_linden: int
    extra_prims: int = 0
    effective_prim_allowance: int = 0


class RentalUnitOut(BaseModel):
    id: int
    unit_id: int | None = None
    unit_code: str
    name: str
    region_name: str
    parcel_name: str
    parcel_uuid: str
    slurl: str
    prim_allowance: int
    price_per_week: int
    min_weeks: int
    max_weeks: int
    grace_hours: int
    group_uuid: str
    group_role_uuid: str
    no_rez_role_uuid: str
    max_co_tenants: int
    extra_prim_price_per_week: float
    max_extra_prims: int
    prim_return_grace_hours: int
    current_prim_usage: int
    prim_over_limit: bool
    prim_over_limit_since: datetime | None = None
    prim_last_checked_at: datetime | None = None
    status: str
    box_online: bool
    box_object_key: str
    box_position: str
    box_last_seen_at: datetime | None
    active_lease: LeaseSummaryOut | None = None


class ManualExtendRequest(BaseModel):
    days: float = Field(gt=0, le=365)
    note: str = Field(default="Admin manual extension", max_length=256)


class AdminCoTenantAddRequest(BaseModel):
    avatar_uuid: str = Field(min_length=4, max_length=64)
    avatar_name: str = Field(default="", max_length=128)


class PaymentLedgerOut(BaseModel):
    id: int
    tx_id: str
    unit_id: int
    unit_code: str
    lease_id: int | None
    payer_uuid: str
    payer_name: str
    amount_linden: int
    weeks_added: float
    source: str
    note: str
    created_at: datetime


class DashboardStatsOut(BaseModel):
    total_units: int
    vacant_units: int
    occupied_units: int
    grace_units: int
    online_boxes: int
    expiring_within_24h: int
    total_revenue_linden: int


# ---------- Group Bot Schemas ----------
class GroupBotConfigUpdate(BaseModel):
    enabled: bool = True
    provider: Literal["mock", "pikkubot", "smartbots", "corrade", "webhook"] = "mock"
    endpoint_url: str = Field(default="", max_length=512)
    bot_name: str = Field(default="", max_length=128)
    api_key: str | None = Field(default=None, max_length=256)
    bot_secret: str | None = Field(default=None, max_length=256)
    default_group_uuid: str = Field(default="", max_length=64)
    default_role_uuid: str = Field(default="", max_length=64)
    default_no_rez_role_uuid: str = Field(default="", max_length=64)


class GroupBotConfigOut(BaseModel):
    enabled: bool
    provider: str
    endpoint_url: str
    bot_name: str
    has_api_key: bool
    has_bot_secret: bool
    default_group_uuid: str
    default_role_uuid: str
    default_no_rez_role_uuid: str
    updated_at: datetime


class GroupBotTaskOut(BaseModel):
    id: int
    unit_id: int | None
    unit_code: str
    lease_id: int | None
    action: str
    avatar_uuid: str
    avatar_name: str
    group_uuid: str
    role_uuid: str
    provider: str
    status: str
    response_text: str
    attempts: int
    created_at: datetime
    executed_at: datetime | None


class GroupBotTestInviteRequest(BaseModel):
    avatar_uuid: str = Field(min_length=4, max_length=64)
    avatar_name: str = Field(default="", max_length=128)
    group_uuid: str = Field(default="", max_length=64)
    role_uuid: str = Field(default="", max_length=64)


# ---------- SL In-World Schemas ----------
class SlHeartbeatRequest(BaseModel):
    unit_code: str
    object_key: str = ""
    region_name: str = ""
    parcel_uuid: str = ""
    position: str = ""
    http_url: str = ""
    timestamp: int
    signature: str


class SlPaymentRequest(BaseModel):
    tx_id: str = Field(min_length=4, max_length=128)
    unit_code: str
    payer_uuid: str = Field(min_length=4, max_length=64)
    payer_name: str = Field(min_length=1, max_length=128)
    amount_linden: int = Field(ge=1)
    timestamp: int
    signature: str


class SlCoTenantRequest(BaseModel):
    unit_code: str
    actor_uuid: str
    action: Literal["add", "remove"]
    target_uuid: str
    target_name: str = ""
    timestamp: int
    signature: str


class SlReinviteRequest(BaseModel):
    unit_code: str
    actor_uuid: str
    timestamp: int
    signature: str


class SlBoxStateOut(BaseModel):
    ok: bool = True
    unit_code: str
    unit_name: str
    status: str
    price_per_week: int
    prim_allowance: int
    quick_pay_buttons: list[int]
    tenant_uuid: str | None = None
    tenant_name: str | None = None
    co_tenants: list[CoTenantItem] = []
    expires_at: datetime | None = None
    remaining_seconds: int = 0
    hover_text: str
    hover_color: list[float]  # [r, g, b] in 0..1 for llSetText
    slurl: str = ""
    message: str = ""


class SlPrimReportRequest(BaseModel):
    parcel_uuid: str = Field(default="", max_length=64)
    region_name: str = Field(default="", max_length=128)
    usage_by_owner: dict[str, int] = Field(default_factory=dict)
    timestamp: int
    signature: str


class SlPrimUnitAlert(BaseModel):
    unit_code: str
    tenant_uuid: str
    tenant_name: str
    affected_uuids: list[str]
    used_prims: int
    prim_allowance: int
    over_limit: bool
    role_changed: bool
    action: str  # "restricted" | "restored" | "return_objects" | "unchanged"
    over_limit_hours: float = 0.0
    return_targets: list[str] = Field(default_factory=list)


class SlPendingReturnItem(BaseModel):
    task_id: int
    unit_code: str
    target_uuid: str
    target_name: str
    reason: str


class SlPrimReportResponse(BaseModel):
    ok: bool = True
    checked_units: int
    over_limit_units: int
    alerts: list[SlPrimUnitAlert]
    pending_returns: list[SlPendingReturnItem] = Field(default_factory=list)


class ObjectReturnTaskOut(BaseModel):
    id: int
    unit_code: str
    lease_id: int | None
    parcel_uuid: str
    region_name: str
    target_uuid: str
    target_name: str
    reason: str
    status: str
    note: str
    created_at: datetime
    executed_at: datetime | None


class SlExtraPrimQuoteRequest(BaseModel):
    unit_code: str
    actor_uuid: str
    extra_prims: int = Field(ge=1, le=50000)
    timestamp: int
    signature: str


class SlExtraPrimQuoteResponse(BaseModel):
    ok: bool = True
    unit_code: str
    extra_prims: int
    current_extra_prims: int
    new_total_allowance: int
    remaining_hours: int
    price_per_prim_week: float
    cost_linden: int
    expires_in_seconds: int = 900
    message: str = ""


class CloneSpecItem(BaseModel):
    unit_code: str
    name: str
    floor_index: int
    z_offset: float
    binding_id: int = 0
    slurl: str = ""


class BatchReplicateRequest(BaseModel):
    master_unit_code: str = Field(min_length=1, max_length=64)
    master_slurl: str = Field(default="", max_length=256)
    total_count: int = Field(ge=2, le=50)
    height_step: float = Field(ge=-1000.0, le=1000.0)
    code_prefix: str = Field(default="", max_length=32)
    start_number: int | None = Field(default=None, ge=0, le=99999)
    zero_pad: int | None = Field(default=None, ge=1, le=6)
    name_prefix: str = Field(default="", max_length=120)
    start_binding_id: int = Field(default=0, ge=0)
    deploy_rental_box: bool = True
    deploy_skybox_hub: bool = True


class BatchReplicateResponse(BaseModel):
    ok: bool = True
    master_unit_code: str
    master_name: str = ""
    master_slurl: str = ""
    total_count: int
    height_step: float
    created_units: list[str]
    clones: list[CloneSpecItem]
    command_ids: list[int]


class DeployCommandOut(BaseModel):
    id: int
    master_unit_code: str
    target_type: str
    total_count: int
    height_step: float
    clones: list[CloneSpecItem]
    status: str
    created_at: datetime
    dispatched_at: datetime | None


class SlDeployPollResponse(BaseModel):
    ok: bool = True
    has_job: bool = False
    command_id: int = 0
    master_unit_code: str = ""
    master_name: str = ""
    target_type: str = ""
    height_step: float = 0.0
    clones: list[CloneSpecItem] = Field(default_factory=list)
