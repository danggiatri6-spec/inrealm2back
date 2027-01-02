"""ORM models matching the shared data contract."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    BigInteger,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class OwnerCredential(Base):
    """A separately revocable API credential belonging to one InRealm owner."""

    __tablename__ = "owner_credentials"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(128), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    label: Mapped[str] = mapped_column(String(160), default="")
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Scene(Base):
    __tablename__ = "scenes"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(128), index=True)
    title: Mapped[str] = mapped_column(String(160))
    description: Mapped[str] = mapped_column(Text, default="")
    visibility: Mapped[str] = mapped_column(String(32), default="private")  # private|unlisted|public
    status: Mapped[str] = mapped_column(String(32), default="draft")  # draft|pending_review|published
    current_revision: Mapped[int] = mapped_column(Integer, default=0)
    source_scene_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    revisions: Mapped[list[SceneRevision]] = relationship(back_populates="scene", cascade="all, delete-orphan")
    assets: Mapped[list[Asset]] = relationship(back_populates="scene", cascade="all, delete-orphan")
    bindings: Mapped[list[RegionBinding]] = relationship(back_populates="scene", cascade="all, delete-orphan")


class SceneAvatarGrant(Base):
    """Explicit permission for one SL avatar to rez one non-public scene."""

    __tablename__ = "scene_avatar_grants"
    __table_args__ = (UniqueConstraint("scene_id", "avatar_uuid", name="uq_scene_avatar_grant"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scene_id: Mapped[str] = mapped_column(ForeignKey("scenes.id", ondelete="CASCADE"), index=True)
    avatar_uuid: Mapped[str] = mapped_column(String(36), index=True)
    granted_by_owner_id: Mapped[str] = mapped_column(String(128), index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SceneRevision(Base):
    __tablename__ = "scene_revisions"
    __table_args__ = (UniqueConstraint("scene_id", "revision_number", name="uq_scene_revision"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scene_id: Mapped[str] = mapped_column(ForeignKey("scenes.id"), index=True)
    revision_number: Mapped[int] = mapped_column(Integer)
    manifest_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    scene: Mapped[Scene] = relationship(back_populates="revisions")
    asset_links: Mapped[list[RevisionAsset]] = relationship(back_populates="revision", cascade="all, delete-orphan")


class Asset(Base):
    """Content-addressed asset belonging to a Scene (logical path is mutable across revisions)."""

    __tablename__ = "assets"
    __table_args__ = (UniqueConstraint("scene_id", "asset_path", "sha256", name="uq_scene_path_sha"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scene_id: Mapped[str] = mapped_column(ForeignKey("scenes.id"), index=True)
    asset_path: Mapped[str] = mapped_column(String(512))
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    size_bytes: Mapped[int] = mapped_column(Integer)
    media_type: Mapped[str] = mapped_column(String(128), default="application/octet-stream")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    scene: Mapped[Scene] = relationship(back_populates="assets")


class RevisionAsset(Base):
    """Immutable snapshot of which digest a revision used for a path."""

    __tablename__ = "revision_assets"
    __table_args__ = (UniqueConstraint("revision_id", "asset_path", name="uq_rev_path"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    revision_id: Mapped[int] = mapped_column(ForeignKey("scene_revisions.id"), index=True)
    asset_path: Mapped[str] = mapped_column(String(512))
    sha256: Mapped[str] = mapped_column(String(64))
    size_bytes: Mapped[int] = mapped_column(Integer)
    media_type: Mapped[str] = mapped_column(String(128))

    revision: Mapped[SceneRevision] = relationship(back_populates="asset_links")


class GatewayCredential(Base):
    __tablename__ = "gateway_credentials"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # gateway_id
    owner_id: Mapped[str] = mapped_column(String(128), index=True)
    token_hash: Mapped[str] = mapped_column(String(128), unique=True)
    label: Mapped[str] = mapped_column(String(160), default="")
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_region_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_region_corner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_binding_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_layer_count: Mapped[int | None] = mapped_column(Integer, nullable=True)

    bindings: Mapped[list[RegionBinding]] = relationship(back_populates="gateway")


class RegionBinding(Base):
    __tablename__ = "region_bindings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    gateway_id: Mapped[str] = mapped_column(ForeignKey("gateway_credentials.id"), index=True)
    scene_id: Mapped[str] = mapped_column(ForeignKey("scenes.id"), index=True)
    region_name: Mapped[str] = mapped_column(String(128), default="")
    region_corner: Mapped[str] = mapped_column(String(128), default="")
    parcel_id: Mapped[str] = mapped_column(String(128), default="")
    anchor_x: Mapped[float] = mapped_column(default=0.0)
    anchor_y: Mapped[float] = mapped_column(default=0.0)
    anchor_z: Mapped[float] = mapped_column(default=0.0)
    placement_mode: Mapped[str] = mapped_column(String(32), default="parcel_center")
    offset_x: Mapped[float] = mapped_column(default=0.0)
    offset_y: Mapped[float] = mapped_column(default=0.0)
    offset_z: Mapped[float] = mapped_column(default=0.0)
    rotation_yaw_deg: Mapped[float] = mapped_column(default=0.0)
    elevation_mode: Mapped[str] = mapped_column(String(32), default="parcel_ground")
    fixed_altitude_m: Mapped[float | None] = mapped_column(nullable=True, default=None)
    hide_outside_parcel: Mapped[bool] = mapped_column(Boolean, default=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    active_rezzer_scene: Mapped[str] = mapped_column(String(128), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    gateway: Mapped[GatewayCredential] = relationship(back_populates="bindings")
    scene: Mapped[Scene] = relationship(back_populates="bindings")
    rezzer_presets: Mapped[list[RezzerScenePreset]] = relationship(
        back_populates="binding",
        cascade="all, delete-orphan",
    )


class RezzerScenePreset(Base):
    __tablename__ = "rezzer_scene_presets"
    __table_args__ = (
        UniqueConstraint("binding_id", "rezzer_scene_name", name="uq_binding_rezzer_scene"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_id: Mapped[str] = mapped_column(String(128), index=True)
    binding_id: Mapped[int] = mapped_column(ForeignKey("region_bindings.id", ondelete="CASCADE"), index=True)
    rezzer_scene_name: Mapped[str] = mapped_column(String(128))
    inrealm_scene_id: Mapped[str] = mapped_column(ForeignKey("scenes.id"), index=True)
    label: Mapped[str] = mapped_column(String(160), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    binding: Mapped[RegionBinding] = relationship(back_populates="rezzer_presets")


class PreviewTicket(Base):
    __tablename__ = "preview_tickets"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # opaque ticket id
    ticket_hash: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    scene_id: Mapped[str] = mapped_column(String(128), index=True)
    revision_number: Mapped[int] = mapped_column(Integer)
    # SHA-256 of the external SL avatar UUID; raw visitor identifiers are not retained.
    avatar_id: Mapped[str] = mapped_column(String(64), index=True)
    gateway_id: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    redeemed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AssetGrant(Base):
    """Short-lived grant for a single asset path+sha."""

    __tablename__ = "asset_grants"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    grant_hash: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    scene_id: Mapped[str] = mapped_column(String(128))
    revision_number: Mapped[int] = mapped_column(Integer)
    asset_path: Mapped[str] = mapped_column(String(512))
    sha256: Mapped[str] = mapped_column(String(64))
    gateway_id: Mapped[str] = mapped_column(String(64), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OwnerStorageUsage(Base):
    """Per-owner logical storage quota and usage counter."""

    __tablename__ = "owner_storage_usage"

    owner_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    used_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    quota_bytes: Mapped[int] = mapped_column(BigInteger)


class OwnerAssetBlob(Base):
    """Unique content digests charged once to each owner."""

    __tablename__ = "owner_asset_blobs"

    owner_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    size_bytes: Mapped[int] = mapped_column(BigInteger)

class BlobUploadIntent(Base):
    """Durable record of an in-flight content-addressed object write.

    The intent is committed before storage I/O so a process crash can be
    diagnosed without guessing whether an unreferenced blob is safe to delete.
    """

    __tablename__ = "blob_upload_intents"
    __table_args__ = (
        # Keep the state machine constrained even when writes bypass the ORM.
        CheckConstraint(
            "state IN ('pending', 'stored', 'committed', 'failed')",
            name="ck_blob_upload_intent_state",
        ),
        CheckConstraint(
            "size_bytes >= 0",
            name="ck_blob_upload_intent_size_nonnegative",
        ),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    owner_id: Mapped[str] = mapped_column(String(128), index=True)
    scene_id: Mapped[str] = mapped_column(String(128), index=True)
    asset_path: Mapped[str] = mapped_column(String(512))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    media_type: Mapped[str] = mapped_column(String(128))
    state: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)

class SceneDeployment(Base):
    """Tracks an automated SL native deployment job executed by a Hybrid Viewer Agent."""

    __tablename__ = "scene_deployments"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(128), index=True)
    scene_id: Mapped[str] = mapped_column(ForeignKey("scenes.id"), index=True)
    revision_number: Mapped[int] = mapped_column(Integer)
    gateway_id: Mapped[str] = mapped_column(ForeignKey("gateway_credentials.id"), index=True)
    region_name: Mapped[str] = mapped_column(String(128), default="")
    region_corner: Mapped[str] = mapped_column(String(128), default="")
    # queued | downloading | parsing | uploading_meshes | uploading_materials | creating_objects | applying_transforms | completed | failed
    status: Mapped[str] = mapped_column(String(32), default="queued", index=True)
    claim_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    stage: Mapped[str] = mapped_column(String(64), default="queued")
    upload_progress: Mapped[int] = mapped_column(Integer, default=0)
    deploy_progress: Mapped[int] = mapped_column(Integer, default=0)
    sl_object_count: Mapped[int] = mapped_column(Integer, default=0)
    node_mappings_json: Mapped[str] = mapped_column(Text, default="[]")
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class InRealmSLInventoryItem(Base):
    """An InRealm zero-LI entitlement owned by one SL avatar (or awaiting username claim)."""

    __tablename__ = "inrealm_sl_inventory_items"
    __table_args__ = (UniqueConstraint("purchase_ref", name="uq_inrealm_purchase_ref"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    sl_avatar_uuid: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    sl_username: Mapped[str] = mapped_column(String(64), index=True)
    purchase_ref: Mapped[str] = mapped_column(String(128))
    asset_id: Mapped[str] = mapped_column(String(128), index=True)
    asset_url: Mapped[str] = mapped_column(String(2048))
    name: Mapped[str] = mapped_column(String(160))
    category: Mapped[str] = mapped_column(String(64), default="decor")
    allow_copy: Mapped[bool] = mapped_column(Boolean, default=True)
    deployed_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class InRealmParcelInstance(Base):
    """Persisted parcel placement; all transforms are stored in viewer world units."""

    __tablename__ = "inrealm_parcel_instances"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    parcel_uuid: Mapped[str] = mapped_column(String(36), index=True)
    owner_avatar_uuid: Mapped[str] = mapped_column(String(36), index=True)
    inventory_item_id: Mapped[str] = mapped_column(
        ForeignKey("inrealm_sl_inventory_items.id"), index=True
    )
    asset_id: Mapped[str] = mapped_column(String(128), index=True)
    asset_url: Mapped[str] = mapped_column(String(2048))
    name: Mapped[str] = mapped_column(String(160))
    allow_copy: Mapped[bool] = mapped_column(Boolean, default=True)
    position_json: Mapped[str] = mapped_column(Text, default="[0,0,0]")
    rotation_json: Mapped[str] = mapped_column(Text, default="[0,0,0]")
    scale_json: Mapped[str] = mapped_column(Text, default="[1,1,1]")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class InRealmParcelAccess(Base):
    """Owner-managed build ACL for a parcel.

    Parcel ownership is provisioned by a trusted InRealm owner account; it is
    not inferred from viewer-supplied identity headers.
    """

    __tablename__ = "inrealm_parcel_access"

    parcel_uuid: Mapped[str] = mapped_column(String(36), primary_key=True)
    manager_owner_id: Mapped[str] = mapped_column(String(128), index=True)
    parcel_owner_avatar_uuid: Mapped[str] = mapped_column(String(36))
    builder_avatar_uuids_json: Mapped[str] = mapped_column(Text, default="[]")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class InRealmSceneAllowedAvatar(Base):
    """Database-backed allowlist and L$/week billing state for SL scene users."""

    __tablename__ = "inrealm_scene_allowed_avatars"

    avatar_name: Mapped[str] = mapped_column(String(128), primary_key=True)
    label: Mapped[str] = mapped_column(String(128), default="")
    role: Mapped[str] = mapped_column(String(32), default="user")  # "user" | "creator"
    price_linden_per_week_scene: Mapped[int] = mapped_column(Integer, default=65)
    max_concurrent_scenes: Mapped[int] = mapped_column(Integer, default=1)
    paid_balance_linden: Mapped[int] = mapped_column(Integer, default=0)
    auto_bill_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_billed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RegionOwnerGrant(Base):
    """Trusted grant of region-level scene/build management to one SL avatar."""

    __tablename__ = "inrealm_region_owner_grants"
    __table_args__ = (UniqueConstraint("avatar_uuid", "region_name", "region_corner", name="uq_inrealm_region_owner_scope"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    avatar_uuid: Mapped[str] = mapped_column(String(36), index=True)
    region_name: Mapped[str] = mapped_column(String(128), index=True)
    region_corner: Mapped[str] = mapped_column(String(128), default="")
    granted_by_owner_id: Mapped[str] = mapped_column(String(128), index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ViewerSession(Base):
    """A server-issued viewer session bound to exactly one SL avatar.

    The raw session token is returned once at provisioning time and only its
    SHA-256 hash is stored. Viewer requests are authenticated exclusively by
    this token; avatar UUID / username are read from this row, never from
    client-supplied identity headers.
    """

    __tablename__ = "viewer_sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    avatar_uuid: Mapped[str] = mapped_column(String(36), index=True)
    username: Mapped[str] = mapped_column(String(64))
    label: Mapped[str] = mapped_column(String(160), default="")
    attestation_ref: Mapped[str] = mapped_column(String(160), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class StreamSession(Base):
    """A PC Viewer -> phone WebRTC stream owned by an InRealm owner.

    One owner/avatar may have multiple independent sessions. Raw publisher
    tokens are never stored; only their SHA-256 hashes are persisted.
    """

    __tablename__ = "stream_sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(128), index=True)
    publisher_token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    quality_preset: Mapped[str] = mapped_column(String(16), default="480p24")
    max_watchers: Mapped[int] = mapped_column(Integer, default=1)
    allow_control: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    viewers_revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_publisher_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class StreamViewTicket(Base):
    """Single-use, short-lived ticket redeemed by a phone watch page."""

    __tablename__ = "stream_view_tickets"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(ForeignKey("stream_sessions.id"), index=True)
    ticket_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    redeemed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)


class StreamViewCredential(Base):
    """Short-lived, individually revocable credential for a phone watcher."""

    __tablename__ = "stream_view_credentials"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(ForeignKey("stream_sessions.id"), index=True)
    ticket_id: Mapped[str | None] = mapped_column(ForeignKey("stream_view_tickets.id"), nullable=True)
    credential_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class InRealmAiHelpConfig(Base):
    """Singleton server-side configuration for the InRealm Viewer AI Help module.

    Stores the DeepSeek (or OpenAI-compatible) API key and the official User Guide
    knowledge base managed from the Owner Admin Console. The raw API key is never
    exposed to the Viewer or returned verbatim to the browser.
    """

    __tablename__ = "inrealm_ai_help_config"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default="default")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    provider: Mapped[str] = mapped_column(String(32), default="deepseek")
    api_base_url: Mapped[str] = mapped_column(String(256), default="https://api.deepseek.com")
    model_name: Mapped[str] = mapped_column(String(64), default="deepseek-flash")
    api_key: Mapped[str] = mapped_column(Text, default="")
    user_guide_markdown: Mapped[str] = mapped_column(Text, default="")
    refusal_message: Mapped[str] = mapped_column(Text, default="")
    max_tokens: Mapped[int] = mapped_column(Integer, default=350)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
