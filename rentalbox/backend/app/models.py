"""SQLAlchemy ORM models for SL Rental Units, Leases, Payment Ledger, and Group Bot."""
from __future__ import annotations

from datetime import datetime, timezone
from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class RentalUnit(Base):
    __tablename__ = "rental_units"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    unit_code: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(160))
    region_name: Mapped[str] = mapped_column(String(128), default="")
    parcel_name: Mapped[str] = mapped_column(String(128), default="")
    parcel_uuid: Mapped[str] = mapped_column(String(64), default="")
    slurl: Mapped[str] = mapped_column(String(256), default="")
    prim_allowance: Mapped[int] = mapped_column(Integer, default=150)
    price_per_week: Mapped[int] = mapped_column(Integer, default=250)  # L$
    min_weeks: Mapped[int] = mapped_column(Integer, default=1)
    max_weeks: Mapped[int] = mapped_column(Integer, default=12)
    grace_hours: Mapped[int] = mapped_column(Integer, default=24)
    # SL Group Bot settings per unit (falls back to GroupBotConfig defaults if empty)
    group_uuid: Mapped[str] = mapped_column(String(64), default="")
    group_role_uuid: Mapped[str] = mapped_column(String(64), default="")
    no_rez_role_uuid: Mapped[str] = mapped_column(String(64), default="")
    max_co_tenants: Mapped[int] = mapped_column(Integer, default=5)
    extra_prim_price_per_week: Mapped[float] = mapped_column(Float, default=1.0)
    max_extra_prims: Mapped[int] = mapped_column(Integer, default=500)
    prim_return_grace_hours: Mapped[int] = mapped_column(Integer, default=24)
    current_prim_usage: Mapped[int] = mapped_column(Integer, default=0)
    prim_over_limit: Mapped[bool] = mapped_column(Boolean, default=False)
    prim_over_limit_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    prim_last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # vacant | occupied | grace_period | maintenance
    status: Mapped[str] = mapped_column(String(32), default="vacant", index=True)

    # SL In-World Rental Box telemetry
    box_object_key: Mapped[str] = mapped_column(String(64), default="")
    box_http_url: Mapped[str] = mapped_column(String(512), default="")
    box_position: Mapped[str] = mapped_column(String(64), default="")
    box_last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    leases: Mapped[list[Lease]] = relationship(back_populates="unit", cascade="all, delete-orphan")


class Lease(Base):
    __tablename__ = "leases"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    unit_id: Mapped[int] = mapped_column(ForeignKey("rental_units.id"), index=True)
    tenant_uuid: Mapped[str] = mapped_column(String(64), index=True)
    tenant_name: Mapped[str] = mapped_column(String(128))
    co_tenants_json: Mapped[str] = mapped_column(Text, default="[]")
    # active | grace_period | expired | terminated
    status: Mapped[str] = mapped_column(String(32), default="active", index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    total_paid_linden: Mapped[int] = mapped_column(Integer, default=0)
    extra_prims: Mapped[int] = mapped_column(Integer, default=0)
    pending_extra_prims: Mapped[int] = mapped_column(Integer, default=0)
    pending_extra_cost_linden: Mapped[int] = mapped_column(Integer, default=0)
    pending_extra_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reminder_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    unit: Mapped[RentalUnit] = relationship(back_populates="leases")
    payments: Mapped[list[PaymentLedger]] = relationship(back_populates="lease")


class PaymentLedger(Base):
    __tablename__ = "payment_ledger"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tx_id: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    unit_id: Mapped[int] = mapped_column(ForeignKey("rental_units.id"), index=True)
    lease_id: Mapped[int | None] = mapped_column(ForeignKey("leases.id"), nullable=True, index=True)
    payer_uuid: Mapped[str] = mapped_column(String(64), index=True)
    payer_name: Mapped[str] = mapped_column(String(128))
    amount_linden: Mapped[int] = mapped_column(Integer)
    weeks_added: Mapped[float] = mapped_column(Float, default=0.0)
    # sl_rental_box | admin_manual | refund
    source: Mapped[str] = mapped_column(String(32), default="sl_rental_box")
    note: Mapped[str] = mapped_column(String(256), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    lease: Mapped[Lease | None] = relationship(back_populates="payments")


class GroupBotConfig(Base):
    __tablename__ = "group_bot_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # mock | pikkubot | smartbots | corrade | webhook
    provider: Mapped[str] = mapped_column(String(32), default="mock")
    endpoint_url: Mapped[str] = mapped_column(String(512), default="")
    bot_name: Mapped[str] = mapped_column(String(128), default="")
    api_key: Mapped[str] = mapped_column(String(256), default="")
    bot_secret: Mapped[str] = mapped_column(String(256), default="")
    default_group_uuid: Mapped[str] = mapped_column(String(64), default="")
    default_role_uuid: Mapped[str] = mapped_column(String(64), default="")
    default_no_rez_role_uuid: Mapped[str] = mapped_column(String(64), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class GroupBotTask(Base):
    __tablename__ = "group_bot_tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    unit_id: Mapped[int | None] = mapped_column(ForeignKey("rental_units.id"), nullable=True, index=True)
    lease_id: Mapped[int | None] = mapped_column(ForeignKey("leases.id"), nullable=True, index=True)
    # invite | eject
    action: Mapped[str] = mapped_column(String(16), index=True)
    avatar_uuid: Mapped[str] = mapped_column(String(64), index=True)
    avatar_name: Mapped[str] = mapped_column(String(128), default="")
    group_uuid: Mapped[str] = mapped_column(String(64), default="")
    role_uuid: Mapped[str] = mapped_column(String(64), default="")
    provider: Mapped[str] = mapped_column(String(32), default="mock")
    # pending | sent | skipped | failed
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    response_text: Mapped[str] = mapped_column(Text, default="")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ObjectReturnTask(Base):
    __tablename__ = "object_return_tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    unit_id: Mapped[int | None] = mapped_column(ForeignKey("rental_units.id"), nullable=True, index=True)
    lease_id: Mapped[int | None] = mapped_column(ForeignKey("leases.id"), nullable=True, index=True)
    unit_code: Mapped[str] = mapped_column(String(64), default="")
    parcel_uuid: Mapped[str] = mapped_column(String(64), default="", index=True)
    region_name: Mapped[str] = mapped_column(String(128), default="", index=True)
    target_uuid: Mapped[str] = mapped_column(String(64), index=True)
    target_name: Mapped[str] = mapped_column(String(128), default="")
    # lease_expired | lease_terminated | prim_over_limit
    reason: Mapped[str] = mapped_column(String(32), default="lease_expired")
    # pending | dispatched | skipped
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    note: Mapped[str] = mapped_column(String(256), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class BoxDeployCommand(Base):
    __tablename__ = "box_deploy_commands"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    master_unit_code: Mapped[str] = mapped_column(String(64), index=True)
    # rental_box | skybox_hub
    target_type: Mapped[str] = mapped_column(String(32), index=True)
    total_count: Mapped[int] = mapped_column(Integer, default=1)
    height_step: Mapped[float] = mapped_column(Float, default=100.0)
    clones_json: Mapped[str] = mapped_column(Text, default="[]")
    # pending | dispatched
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
