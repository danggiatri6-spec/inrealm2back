"""Pydantic request/response models."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ErrorBody(BaseModel):
    code: str
    message: str
    requestId: str | None = None


class ErrorEnvelope(BaseModel):
    error: ErrorBody


class OwnerCredentialCreate(BaseModel):
    owner_id: str = Field(min_length=3, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:@-]*$")
    label: str = Field(default="", max_length=160)


class OwnerCredentialOut(BaseModel):
    credential_id: str
    owner_id: str
    api_key: str
    created_at: datetime


class OwnerCredentialRevokeOut(BaseModel):
    credential_id: str
    revoked: bool
    revoked_at: datetime


class SceneCreate(BaseModel):
    title: str = Field(min_length=1, max_length=160)
    description: str = Field(default="", max_length=4000)
    visibility: str = Field(default="private", pattern="^(private|unlisted|public)$")


class SceneUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=160)
    description: str | None = Field(default=None, max_length=4000)
    visibility: str | None = Field(default=None, pattern="^(private|unlisted|public)$")
    # Status transitions are admin-controlled and intentionally not owner-editable.


class SceneOut(BaseModel):
    id: str
    owner_id: str
    title: str
    description: str
    visibility: str
    status: str
    current_revision: int
    source_scene_id: str | None
    created_at: datetime
    updated_at: datetime


class RevisionCreate(BaseModel):
    manifest: dict[str, Any]


class RevisionOut(BaseModel):
    scene_id: str
    revision_number: int
    manifest: dict[str, Any]
    created_at: datetime


class RevisionAssetChange(BaseModel):
    path: str
    from_sha256: str | None = None
    to_sha256: str | None = None


class RevisionCompareOut(BaseModel):
    scene_id: str
    from_revision: int
    to_revision: int
    manifest_changed_paths: list[str]
    assets_added: list[RevisionAssetChange]
    assets_removed: list[RevisionAssetChange]
    assets_changed: list[RevisionAssetChange]


class SceneAssetOut(BaseModel):
    path: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int
    media_type: str
    uploaded_at: datetime | None = None
    referenced_by_revisions: list[int]
    referenced: bool
    current_revision_referenced: bool


class SceneManifestAssetReference(BaseModel):
    path: str
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    revision_linked: bool
    upload_metadata_present: bool


class SceneAssetInventoryOut(BaseModel):
    scene_id: str
    current_revision: int
    total_assets: int
    referenced_assets: int
    unreferenced_assets: int
    manifest_references: list[SceneManifestAssetReference]
    manifest_missing_revision_links: list[str]
    manifest_missing_metadata_assets: list[str]
    manifest_validation_error: str | None = None
    assets: list[SceneAssetOut]


class GatewayCreate(BaseModel):
    label: str = Field(default="", max_length=160)


class GatewayOut(BaseModel):
    id: str
    label: str
    token: str | None = None  # only on create
    revoked: bool
    created_at: datetime


class GatewayStatusOut(BaseModel):
    gateway_id: str
    label: str
    revoked: bool
    online: bool
    seconds_since_seen: int | None = None
    last_seen_at: datetime | None = None
    last_region_name: str | None = None
    last_region_corner: str | None = None
    last_binding_id: int | None = None
    last_layer_count: int = 0


class GatewayStatusListOut(BaseModel):
    online_threshold_seconds: int
    items: list[GatewayStatusOut]


class BindingCreate(BaseModel):
    gateway_id: str
    scene_id: str
    region_name: str = ""
    region_corner: str = ""
    parcel_id: str = ""
    anchor_x: float = 0.0
    anchor_y: float = 0.0
    anchor_z: float = 0.0
    placement_mode: str = Field(default="parcel_center", pattern=r"^(parcel_center|manual_anchor)$")
    offset: list[float] = Field(default_factory=lambda: [0.0, 0.0, 0.0], min_length=3, max_length=3)
    rotation_yaw_deg: float = Field(default=0.0, ge=-360.0, le=360.0)
    elevation_mode: str = Field(default="parcel_ground", pattern=r"^(parcel_ground|fixed_altitude)$")
    fixed_altitude_m: float | None = Field(default=None, ge=-1000.0, le=4096.0)
    hide_outside_parcel: bool = True
    enabled: bool = True

    @model_validator(mode="after")
    def validate_scene_root_fields(self) -> BindingCreate:
        import math
        if any(not math.isfinite(v) for v in self.offset):
            raise ValueError("offset values must be finite numbers")
        if not math.isfinite(self.rotation_yaw_deg):
            raise ValueError("rotation_yaw_deg must be finite")
        if self.elevation_mode == "fixed_altitude" and self.fixed_altitude_m is None:
            if self.placement_mode == "manual_anchor":
                self.fixed_altitude_m = self.anchor_z
            else:
                raise ValueError("fixed_altitude_m is required when elevation_mode is fixed_altitude")
        if self.fixed_altitude_m is not None and not math.isfinite(self.fixed_altitude_m):
            raise ValueError("fixed_altitude_m must be finite")
        return self


class BindingUpdate(BaseModel):
    region_name: str | None = Field(default=None, max_length=128)
    region_corner: str | None = Field(default=None, max_length=128)
    parcel_id: str | None = Field(default=None, max_length=128)
    anchor_x: float | None = None
    anchor_y: float | None = None
    anchor_z: float | None = None
    placement_mode: str | None = Field(default=None, pattern=r"^(parcel_center|manual_anchor)$")
    offset: list[float] | None = Field(default=None, min_length=3, max_length=3)
    rotation_yaw_deg: float | None = Field(default=None, ge=-360.0, le=360.0)
    elevation_mode: str | None = Field(default=None, pattern=r"^(parcel_ground|fixed_altitude)$")
    fixed_altitude_m: float | None = Field(default=None, ge=-1000.0, le=4096.0)
    hide_outside_parcel: bool | None = None
    enabled: bool | None = None

    @model_validator(mode="after")
    def validate_scene_root_update(self) -> BindingUpdate:
        import math
        if self.offset is not None and any(not math.isfinite(v) for v in self.offset):
            raise ValueError("offset values must be finite numbers")
        if self.rotation_yaw_deg is not None and not math.isfinite(self.rotation_yaw_deg):
            raise ValueError("rotation_yaw_deg must be finite")
        if self.fixed_altitude_m is not None and not math.isfinite(self.fixed_altitude_m):
            raise ValueError("fixed_altitude_m must be finite")
        return self


class BindingOut(BaseModel):
    id: int
    gateway_id: str
    scene_id: str
    region_name: str
    region_corner: str
    parcel_id: str
    anchor_x: float
    anchor_y: float
    anchor_z: float
    placement_mode: str = "parcel_center"
    offset: list[float] = Field(default_factory=lambda: [0.0, 0.0, 0.0])
    rotation_yaw_deg: float = 0.0
    elevation_mode: str = "parcel_ground"
    fixed_altitude_m: float | None = None
    hide_outside_parcel: bool
    enabled: bool
    active_rezzer_scene: str = ""


class RezzerPresetCreate(BaseModel):
    binding_id: int
    rezzer_scene_name: str = Field(min_length=1, max_length=128)
    inrealm_scene_id: str = Field(min_length=1, max_length=64)
    label: str = Field(default="", max_length=160)


class RezzerPresetOut(BaseModel):
    id: int
    binding_id: int
    region_name: str
    rezzer_scene_name: str
    inrealm_scene_id: str
    inrealm_scene_title: str
    label: str
    is_active: bool
    created_at: datetime


class RezzerSyncRequest(BaseModel):
    binding_id: int = 0
    region_name: str = ""
    parcel_id: str = ""
    rezzer_scene_name: str = ""
    action: str = "poll"  # "poll" | "select"
    occupied: bool = False
    auto_toggle_binding: bool = False


class RezzerSyncResponse(BaseModel):
    ok: bool = True
    binding_id: int
    region_name: str
    active_rezzer_scene: str
    inrealm_scene_id: str
    enabled: bool
    matched_preset: bool = False
    message: str = "" 


class BaseSceneCreateRequest(BaseModel):
    ground_type: Literal[
        "ocean",
        "swiss_meadow",
        "swiss_alpine",
        "snow_alpine",
        "stream_valley",
        "desert_dunes",
        "autumn_plains",
        "forest_glade",
        "desert",
        "snow",
    ] = "ocean"
    sky_preset: Literal["sky1", "sky2", "sky3", "sky4"] = "sky1"
    publish_now: bool = False


class RegionSceneLayerOut(BaseModel):
    binding_id: int
    scene_id: str
    title: str
    revision_number: int
    parcel_id: str
    anchor_position: list[float]
    placement_mode: str = "parcel_center"
    offset: list[float] = Field(default_factory=lambda: [0.0, 0.0, 0.0])
    rotation_yaw_deg: float = 0.0
    elevation_mode: str = "parcel_ground"
    fixed_altitude_m: float | None = None
    audio_stream_url: str = ""
    hide_outside_parcel: bool
    ground_type: str = "ocean"
    ocean_enabled: bool = True
    env_settings: dict[str, Any] = Field(default_factory=dict)
    manifest: dict[str, Any]
    assets: list[AssetGrantOut]


class RegionPresenceRequest(BaseModel):
    region_name: str
    region_corner: str
    gateway_owner_id: str
    avatar_id: str


class RegionPresenceResponse(BaseModel):
    avatar_id: str
    url: str


class AssetGrantOut(BaseModel):
    path: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    url: str
    media_type: str


class PreviewBootstrap(BaseModel):
    scene_id: str
    revision_number: int
    title: str
    manifest: dict[str, Any]
    assets: list[AssetGrantOut]


class AssetIntegrityAuditIn(BaseModel):
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=50, ge=1, le=50)


class AssetIntegrityAuditItem(BaseModel):
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int
    paths: list[str]
    referenced_by_revisions: list[int]
    status: str = Field(pattern=r"^(verified|missing|corrupt|unavailable)$")


class AssetIntegrityAuditOut(BaseModel):
    scene_id: str
    offset: int
    limit: int
    total_digests: int
    checked_count: int
    verified_count: int
    missing_count: int
    corrupt_count: int
    unavailable_count: int
    has_more: bool
    read_only: bool
    deletion_performed: bool
    assets: list[AssetIntegrityAuditItem]


class AssetRepairOut(BaseModel):
    scene_id: str
    asset_path: str
    revision_number: int = Field(ge=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(ge=0)
    restored: bool
    history_modified: bool
    quota_modified: bool

class ScenePackImportOut(BaseModel):
    scene: SceneOut
    revision: RevisionOut
    imported_assets: int

class DeploymentCreate(BaseModel):
    scene_id: str
    revision_number: int | None = Field(default=None, ge=1)
    gateway_id: str
    region_name: str = Field(default="", max_length=128)
    region_corner: str = Field(default="", max_length=128)


class DeploymentNodeMapping(BaseModel):
    source_node_id: str
    mesh_asset_id: str | None = None
    material_asset_id: str | None = None
    sl_object_id: str | None = None
    transform: dict[str, Any] = Field(default_factory=dict)
    deployment_status: str = "pending"


class DeploymentProgressUpdate(BaseModel):
    status: str = Field(
        pattern="^(queued|downloading|parsing|uploading_meshes|uploading_materials|creating_objects|applying_transforms|completed|failed)$"
    )
    stage: str = Field(max_length=64)
    upload_progress: int = Field(ge=0, le=100)
    deploy_progress: int = Field(ge=0, le=100)
    sl_object_count: int = Field(default=0, ge=0)
    node_mappings: list[DeploymentNodeMapping] | None = None
    error_message: str | None = Field(default=None, max_length=4000)


class DeploymentOut(BaseModel):
    id: str
    owner_id: str
    scene_id: str
    scene_title: str
    revision_number: int
    gateway_id: str
    region_name: str
    region_corner: str
    status: str
    stage: str
    upload_progress: int
    deploy_progress: int
    sl_object_count: int
    node_mappings: list[DeploymentNodeMapping]
    error_message: str | None
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None


class AgentDeploymentClaimOut(BaseModel):
    claim_token: str
    deployment: DeploymentOut
    glb_download_url: str | None
    glb_sha256: str | None
    manifest: dict[str, Any]


class StreamSessionCreate(BaseModel):
    quality_preset: Literal["480p24", "540p30", "720p30"] = "480p24"
    max_watchers: int | None = Field(default=None, ge=1, le=4)
    allow_control: bool = False


class StreamControlToggle(BaseModel):
    allow_control: bool


class StreamSessionOut(BaseModel):
    id: str
    status: str
    quality_preset: str
    max_watchers: int
    connected_watchers: int
    allow_control: bool = False
    created_at: datetime
    activated_at: datetime | None
    ended_at: datetime | None
    expires_at: datetime
    viewers_revoked_at: datetime | None


class StreamSessionCreated(StreamSessionOut):
    publisher_token: str


class StreamViewTicketOut(BaseModel):
    ticket: str
    expires_at: datetime
    watch_url: str


class StreamRevokeOut(BaseModel):
    session_id: str
    revoked_at: datetime


class StreamRedeemOut(BaseModel):
    session_id: str
    status: str
    quality_preset: str
    view_credential: str
    credential_expires_at: datetime
    signaling_url: str
    ice_servers: list[dict[str, Any]]
    allow_control: bool = False


class ViewerSessionCreate(BaseModel):
    avatar_uuid: str = Field(min_length=36, max_length=36)
    username: str = Field(min_length=1, max_length=64)
    label: str = Field(default="", max_length=160)
    attestation_ref: str = Field(default="", max_length=160)
    ttl_seconds: int | None = None


class ViewerSessionOut(BaseModel):
    session_id: str
    avatar_uuid: str
    username: str
    label: str
    attestation_ref: str
    created_at: datetime
    expires_at: datetime
    revoked: bool
    revoked_at: datetime | None
    last_used_at: datetime | None


class ViewerSessionCreated(ViewerSessionOut):
    session_token: str


class ViewerSessionListOut(BaseModel):
    sessions: list[ViewerSessionOut]


class ViewerSessionRevokeOut(BaseModel):
    session_id: str
    revoked: bool
    revoked_at: datetime


class ViewerSessionCreate(BaseModel):
    avatar_uuid: str = Field(min_length=36, max_length=36)
    username: str = Field(min_length=1, max_length=64)
    label: str = Field(default="", max_length=160)
    attestation_ref: str = Field(default="", max_length=160)
    ttl_seconds: int | None = None


class ViewerSessionOut(BaseModel):
    session_id: str
    avatar_uuid: str
    username: str
    label: str
    attestation_ref: str
    created_at: datetime
    expires_at: datetime
    revoked: bool
    revoked_at: datetime | None
    last_used_at: datetime | None


class ViewerSessionCreated(ViewerSessionOut):
    session_token: str


class ViewerSessionListOut(BaseModel):
    sessions: list[ViewerSessionOut]


class ViewerSessionRevokeOut(BaseModel):
    session_id: str
    revoked: bool
    revoked_at: datetime
