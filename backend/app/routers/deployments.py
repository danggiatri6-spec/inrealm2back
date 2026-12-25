"""SL native scene deployment jobs (Owner management + SL Hybrid Viewer Agent execution)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import update
from sqlalchemy.orm import Session

from ..config import ASSET_GRANT_TTL, PUBLIC_BASE_URL
from ..database import get_db
from ..models import (
    AssetGrant,
    GatewayCredential,
    RegionBinding,
    RevisionAsset,
    Scene,
    SceneDeployment,
    SceneRevision,
)
from ..schemas import (
    AgentDeploymentClaimOut,
    DeploymentCreate,
    DeploymentNodeMapping,
    DeploymentOut,
    DeploymentProgressUpdate,
)
from ..security import hash_token, new_opaque_id, require_owner, resolve_gateway

router = APIRouter(prefix="/api/v1", tags=["deployments"])


def _deployment_out(row: SceneDeployment, scene_title: str) -> DeploymentOut:
    raw_mappings = json.loads(row.node_mappings_json or "[]")
    mappings = [DeploymentNodeMapping(**m) for m in raw_mappings]
    return DeploymentOut(
        id=row.id,
        owner_id=row.owner_id,
        scene_id=row.scene_id,
        scene_title=scene_title,
        revision_number=row.revision_number,
        gateway_id=row.gateway_id,
        region_name=row.region_name,
        region_corner=row.region_corner,
        status=row.status,
        stage=row.stage,
        upload_progress=row.upload_progress,
        deploy_progress=row.deploy_progress,
        sl_object_count=row.sl_object_count,
        node_mappings=mappings,
        error_message=row.error_message,
        created_at=row.created_at,
        updated_at=row.updated_at,
        completed_at=row.completed_at,
    )


@router.post("/deployments", response_model=DeploymentOut, status_code=201)
def create_deployment(
    body: DeploymentCreate,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> DeploymentOut:
    """Queue a native SL deployment job for a published Scene revision."""
    scene = db.query(Scene).filter(Scene.id == body.scene_id, Scene.owner_id == owner_id).one_or_none()
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")
    if scene.status != "published":
        raise HTTPException(status_code=422, detail="Scene must be published before deploying to Second Life")

    target_rev = body.revision_number if body.revision_number is not None else scene.current_revision
    if target_rev < 1:
        raise HTTPException(status_code=422, detail="Scene has no valid revision to deploy")

    rev = (
        db.query(SceneRevision)
        .filter(SceneRevision.scene_id == scene.id, SceneRevision.revision_number == target_rev)
        .one_or_none()
    )
    if rev is None:
        raise HTTPException(status_code=404, detail="Revision not found")

    gw = (
        db.query(GatewayCredential)
        .filter(GatewayCredential.id == body.gateway_id, GatewayCredential.owner_id == owner_id)
        .one_or_none()
    )
    if gw is None or gw.revoked:
        raise HTTPException(status_code=404, detail="Gateway not found or revoked")

    # Deployment targets must resolve to an enabled binding owned by this
    # exact gateway and scene; caller-supplied region labels cannot bypass it.
    requested_region = body.region_name.strip()
    requested_corner = body.region_corner.strip()
    binding_query = db.query(RegionBinding).filter(
        RegionBinding.gateway_id == gw.id,
        RegionBinding.scene_id == scene.id,
        RegionBinding.enabled.is_(True),
    )
    if requested_region:
        binding_query = binding_query.filter(RegionBinding.region_name == requested_region)
    if requested_corner:
        binding_query = binding_query.filter(RegionBinding.region_corner == requested_corner)
    binding = binding_query.order_by(RegionBinding.id.desc()).first()
    if binding is None:
        raise HTTPException(
            status_code=409,
            detail="Deployment target must match an enabled Scene/Gateway region binding",
        )
    region_name = binding.region_name
    region_corner = binding.region_corner

    now = datetime.now(timezone.utc)
    dep = SceneDeployment(
        id=new_opaque_id("dep_"),
        owner_id=owner_id,
        scene_id=scene.id,
        revision_number=target_rev,
        gateway_id=gw.id,
        region_name=region_name,
        region_corner=region_corner,
        status="queued",
        stage="Queued for SL Hybrid Viewer Agent",
        upload_progress=0,
        deploy_progress=0,
        sl_object_count=0,
        node_mappings_json="[]",
        created_at=now,
        updated_at=now,
    )
    db.add(dep)
    db.commit()
    db.refresh(dep)
    return _deployment_out(dep, scene.title)


@router.get("/deployments", response_model=list[DeploymentOut])
def list_deployments(
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> list[DeploymentOut]:
    rows = (
        db.query(SceneDeployment, Scene.title)
        .join(Scene, Scene.id == SceneDeployment.scene_id)
        .filter(SceneDeployment.owner_id == owner_id)
        .order_by(SceneDeployment.created_at.desc())
        .all()
    )
    return [_deployment_out(dep, title) for dep, title in rows]


@router.post("/deployments/{deployment_id}/retry", response_model=DeploymentOut)
def retry_deployment(
    deployment_id: str,
    owner_id: Annotated[str, Depends(require_owner)],
    db: Session = Depends(get_db),
) -> DeploymentOut:
    row = (
        db.query(SceneDeployment)
        .filter(SceneDeployment.id == deployment_id, SceneDeployment.owner_id == owner_id)
        .one_or_none()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Deployment not found")
    if row.status != "failed":
        raise HTTPException(status_code=409, detail="Only failed deployments can be retried")

    scene = db.query(Scene).filter(Scene.id == row.scene_id).one_or_none()
    if scene is None or scene.status != "published":
        raise HTTPException(status_code=409, detail="Scene must remain published before retrying")

    revision = (
        db.query(SceneRevision)
        .filter(
            SceneRevision.scene_id == scene.id,
            SceneRevision.revision_number == row.revision_number,
        )
        .one_or_none()
    )
    if revision is None:
        raise HTTPException(status_code=409, detail="Deployment revision is no longer available")

    gateway_row = (
        db.query(GatewayCredential)
        .filter(
            GatewayCredential.id == row.gateway_id,
            GatewayCredential.owner_id == owner_id,
            GatewayCredential.revoked.is_(False),
        )
        .one_or_none()
    )
    if gateway_row is None:
        raise HTTPException(status_code=409, detail="Deployment gateway is unavailable or revoked")

    row.status = "queued"
    row.claim_token_hash = None
    row.stage = "Re-queued for SL Hybrid Viewer Agent"
    row.upload_progress = 0
    row.deploy_progress = 0
    row.error_message = None
    row.completed_at = None
    row.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(row)
    return _deployment_out(row, scene.title)


@router.post("/sl/deployments/claim", response_model=AgentDeploymentClaimOut | None)
def claim_next_deployment(
    gateway: GatewayCredential = Depends(resolve_gateway),
    db: Session = Depends(get_db),
) -> AgentDeploymentClaimOut | None:
    """Called by SL Hybrid Viewer Agent to claim the oldest queued deployment for this gateway."""
    dep = (
        db.query(SceneDeployment)
        .filter(
            SceneDeployment.gateway_id == gateway.id,
            SceneDeployment.owner_id == gateway.owner_id,
            SceneDeployment.status == "queued",
        )
        .order_by(SceneDeployment.created_at.asc())
        .first()
    )
    if dep is None:
        return None

    # Atomically transition the selected row from queued to downloading.
    # Concurrent agents may select the same candidate, but only one UPDATE wins.
    now = datetime.now(timezone.utc)
    raw_claim_token = new_opaque_id("dcl_", 32)
    claimed = (
        db.query(SceneDeployment)
        .filter(
            SceneDeployment.id == dep.id,
            SceneDeployment.gateway_id == gateway.id,
            SceneDeployment.owner_id == gateway.owner_id,
            SceneDeployment.status == "queued",
        )
        .update(
            {
                SceneDeployment.status: "downloading",
                SceneDeployment.claim_token_hash: hash_token(raw_claim_token),
                SceneDeployment.stage: "Claimed by SL Hybrid Viewer Agent",
                SceneDeployment.updated_at: now,
            },
            synchronize_session=False,
        )
    )
    if claimed != 1:
        db.rollback()
        return None
    db.commit()
    db.refresh(dep)

    binding = (
        db.query(RegionBinding)
        .filter(
            RegionBinding.gateway_id == gateway.id,
            RegionBinding.scene_id == dep.scene_id,
            RegionBinding.region_name == dep.region_name,
            RegionBinding.region_corner == dep.region_corner,
            RegionBinding.enabled.is_(True),
        )
        .one_or_none()
    )
    if binding is None:
        dep.status = "failed"
        dep.stage = "aborted"
        dep.error_message = "Deployment region binding is no longer enabled"
        dep.claim_token_hash = None
        dep.updated_at = datetime.now(timezone.utc)
        db.commit()
        return None

    scene = db.query(Scene).filter(Scene.id == dep.scene_id).one_or_none()
    if scene is None or scene.status != "published":
        dep.status = "failed"
        dep.stage = "aborted"
        dep.error_message = "Scene is no longer published"
        dep.claim_token_hash = None
        dep.updated_at = datetime.now(timezone.utc)
        db.commit()
        return None

    rev = (
        db.query(SceneRevision)
        .filter(
            SceneRevision.scene_id == scene.id,
            SceneRevision.revision_number == dep.revision_number,
        )
        .one_or_none()
    )
    if rev is None:
        dep.status = "failed"
        dep.stage = "aborted"
        dep.error_message = "Target revision not found"
        dep.claim_token_hash = None
        dep.updated_at = datetime.now(timezone.utc)
        db.commit()
        return None

    # Find primary GLB asset in this revision and issue a short-lived scoped grant
    glb_link = (
        db.query(RevisionAsset)
        .filter(
            RevisionAsset.revision_id == rev.id,
            RevisionAsset.asset_path.like("%.glb"),
        )
        .order_by(RevisionAsset.id.asc())
        .first()
    )

    glb_url = None
    glb_sha = None
    if glb_link is not None:
        raw_grant = new_opaque_id("gr_", 20)
        db.add(
            AssetGrant(
                id=new_opaque_id("ag_"),
                grant_hash=hash_token(raw_grant),
                scene_id=scene.id,
                revision_number=dep.revision_number,
                asset_path=glb_link.asset_path,
                sha256=glb_link.sha256,
                gateway_id=gateway.id,
                expires_at=datetime.now(timezone.utc) + timedelta(seconds=ASSET_GRANT_TTL * 3),
            )
        )
        glb_url = f"{PUBLIC_BASE_URL}/api/v1/delivery/assets/{raw_grant}"
        glb_sha = glb_link.sha256

    # The row was already atomically claimed before issuing any asset grant.
    db.commit()
    db.refresh(dep)

    return AgentDeploymentClaimOut(
        claim_token=raw_claim_token,
        deployment=_deployment_out(dep, scene.title),
        glb_download_url=glb_url,
        glb_sha256=glb_sha,
        manifest=json.loads(rev.manifest_json),
    )


@router.post("/sl/deployments/{deployment_id}/progress", response_model=DeploymentOut)
def report_deployment_progress(
    deployment_id: str,
    body: DeploymentProgressUpdate,
    gateway: GatewayCredential = Depends(resolve_gateway),
    claim_token: Annotated[str | None, Header(alias="X-InRealm-Deployment-Claim")] = None,
    db: Session = Depends(get_db),
) -> DeploymentOut:
    """Called by SL Hybrid Viewer Agent to report real-time upload/deploy stages and SL object mappings."""
    dep = (
        db.query(SceneDeployment)
        .filter(
            SceneDeployment.id == deployment_id,
            SceneDeployment.gateway_id == gateway.id,
            SceneDeployment.owner_id == gateway.owner_id,
        )
        .one_or_none()
    )
    if dep is None:
        raise HTTPException(status_code=404, detail="Deployment not found")
    if not claim_token or not dep.claim_token_hash or hash_token(claim_token) != dep.claim_token_hash:
        raise HTTPException(status_code=409, detail="Invalid or expired deployment claim token")

    scene = db.query(Scene).filter(Scene.id == dep.scene_id).one()
    if dep.status in {"completed", "failed"}:
        raise HTTPException(status_code=409, detail="Terminal deployments cannot be changed")

    progress_rank = {
        "queued": 0,
        "downloading": 1,
        "parsing": 2,
        "uploading_meshes": 3,
        "uploading_materials": 4,
        "creating_objects": 5,
        "applying_transforms": 6,
        "completed": 7,
        "failed": 8,
    }
    if dep.status == "queued":
        raise HTTPException(status_code=409, detail="Deployment must be claimed before progress can be reported")
    if progress_rank[body.status] < progress_rank[dep.status]:
        raise HTTPException(status_code=409, detail="Deployment status cannot move backwards")
    if body.upload_progress < dep.upload_progress or body.deploy_progress < dep.deploy_progress:
        raise HTTPException(status_code=409, detail="Deployment progress cannot move backwards")

    now = datetime.now(timezone.utc)
    dep.status = body.status
    dep.stage = body.stage
    dep.upload_progress = body.upload_progress
    dep.deploy_progress = body.deploy_progress
    dep.sl_object_count = body.sl_object_count
    if body.node_mappings is not None:
        dep.node_mappings_json = json.dumps(
            [m.model_dump() for m in body.node_mappings],
            ensure_ascii=False,
        )
    dep.error_message = body.error_message
    dep.updated_at = now
    if body.status in {"completed", "failed"}:
        dep.completed_at = now
        dep.claim_token_hash = None

    db.commit()
    db.refresh(dep)
    return _deployment_out(dep, scene.title)
