"""InRealm2 Cloud API entrypoint."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.openapi.utils import get_openapi
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from .config import CORS_ALLOWED_ORIGINS, PUBLIC_VIEWER_BASE_URL, REDIS_URL
from .database import engine, init_db
from .routers import deployments, gateways, owners, packs, preview, scenes, sl, inrealm, streams, viewer_sessions
from .schemas import ErrorBody, ErrorEnvelope
from .services.rate_limit import _get_redis
from .services.digest_lock import DigestLockUnavailable

app = FastAPI(title="InRealm2 Cloud API", version="1.0.0")


def _openapi_with_auth_schemes() -> dict:
    """Publish the real credential alternatives as OpenAPI security requirements."""
    if app.openapi_schema:
        return app.openapi_schema

    schema = get_openapi(title=app.title, version=app.version, routes=app.routes)
    schema.setdefault("components", {}).setdefault("securitySchemes", {}).update(
        {
            "OwnerApiKey": {
                "type": "apiKey",
                "in": "header",
                "name": "X-API-Key",
                "description": "Owner API key.",
            },
            "OwnerBearer": {
                "type": "http",
                "scheme": "bearer",
                "bearerFormat": "opaque",
                "description": "Owner API key supplied as a Bearer token.",
            },
            "ProvisioningKey": {
                "type": "apiKey",
                "in": "header",
                "name": "X-InRealm-Provisioning-Key",
                "description": "Privileged provisioning credential; server-side use only.",
            },
            "ViewerSession": {
                "type": "http",
                "scheme": "bearer",
                "bearerFormat": "opaque",
                "description": (
                    "Per-session opaque viewer token minted by server-side provisioning for an "
                    "attested SL avatar. Avatar identity is derived from the stored session; "
                    "client-supplied UUID/username headers are ignored."
                ),
            },
            "GatewayToken": {
                "type": "apiKey",
                "in": "header",
                "name": "X-InRealm-Gateway",
                "description": "SL region gateway credential.",
            },
            "StreamPublisherToken": {
                "type": "apiKey",
                "in": "header",
                "name": "X-InRealm-Stream-Publisher",
                "description": "Session-scoped publisher token returned once when a stream session is created.",
            },
        }
    )

    for path, path_item in schema.get("paths", {}).items():
        for method, operation in path_item.items():
            if method.lower() not in {"get", "post", "put", "patch", "delete"}:
                continue

            security = None
            if path.startswith("/api/v1/admin/owners") or path.startswith("/api/v1/admin/viewer-sessions"):
                security = [{"ProvisioningKey": []}]
            elif path.startswith("/api/v1/sl/"):
                security = [{"GatewayToken": []}]
            elif path.startswith("/api/v1/viewer/"):
                security = [{"ViewerSession": []}]
            elif path.startswith("/api/v1/inrealm/") and path != "/api/v1/inrealm/guest-orders":
                security = [{"ViewerSession": []}]
            elif path in {"/api/v1/stream/sessions", "/api/v1/stream/sessions/{session_id}"}:
                security = [{"OwnerApiKey": []}, {"OwnerBearer": []}]
            elif path.startswith("/api/v1/stream/sessions"):
                security = [{"OwnerApiKey": []}, {"OwnerBearer": []}, {"StreamPublisherToken": []}]
            elif (
                path.startswith("/api/v1/scenes")
                or path.startswith("/api/v1/gateways")
                or path.startswith("/api/v1/bindings")
                or path.startswith("/api/v1/packs")
                or path.startswith("/api/v1/deployments")
            ):
                # OpenAPI list entries are alternatives (OR), not cumulative (AND).
                security = [{"OwnerApiKey": []}, {"OwnerBearer": []}]

            if security is not None:
                operation["security"] = security
                operation["parameters"] = [
                    parameter
                    for parameter in operation.get("parameters", [])
                    if not (
                        parameter.get("in") == "header"
                        and parameter.get("name", "").lower()
                        in {
                            "authorization",
                            "x-api-key",
                            "x-inrealm-provisioning-key",
                            "x-inrealm-gateway",
                            "x-inrealm-viewer-session",
                            "x-inrealm-stream-publisher",
                        }
                    )
                ]

    app.openapi_schema = schema
    return app.openapi_schema


app.openapi = _openapi_with_auth_schemes

# Document only failure statuses that the corresponding route can actually emit.
# These are descriptions, not a claim that all failures share one response body:
# FastAPI HTTPException uses {"detail": ...}, while selected infrastructure
# failures use the typed ErrorEnvelope.
OPENAPI_ERROR_RESPONSES = {
    ("POST", "/api/v1/admin/owners"): {
        401: "Invalid provisioning credential.",
        503: "Owner provisioning is not configured.",
    },
    ("POST", "/api/v1/admin/owners/{credential_id}/revoke"): {
        401: "Invalid provisioning credential.",
        404: "Owner credential not found.",
        503: "Owner provisioning is not configured.",
    },
    ("POST", "/api/v1/scenes"): {401: "Owner authentication failed."},
    ("GET", "/api/v1/scenes"): {401: "Owner authentication failed."},
    ("GET", "/api/v1/scenes/{scene_id}"): {401: "Owner authentication failed.", 404: "Scene not found."},
    ("PATCH", "/api/v1/scenes/{scene_id}"): {401: "Owner authentication failed.", 404: "Scene not found."},
    ("DELETE", "/api/v1/scenes/{scene_id}"): {401: "Owner authentication failed.", 404: "Scene not found.", 409: "Active Region Bindings prevent deletion."},
    ("POST", "/api/v1/deployments"): {401: "Owner authentication failed.", 404: "Scene, Revision, or Gateway not found.", 422: "Scene is not published."},
    ("GET", "/api/v1/deployments"): {401: "Owner authentication failed."},
    ("POST", "/api/v1/deployments/{deployment_id}/retry"): {401: "Owner authentication failed.", 404: "Deployment not found."},
    ("POST", "/api/v1/sl/deployments/claim"): {401: "Gateway authentication failed."},
    ("POST", "/api/v1/sl/deployments/{deployment_id}/progress"): {401: "Gateway authentication failed.", 404: "Deployment not found."},
    ("POST", "/api/v1/scenes/{scene_id}/duplicate"): {401: "Owner authentication failed.", 404: "Scene not found."},
    ("POST", "/api/v1/scenes/{scene_id}/assets/integrity-audit"): {
        401: "Owner authentication failed.",
        404: "Scene not found.",
        429: "Scene asset integrity audit rate limit exceeded.",
        503: "Distributed rate limiting or object storage is unavailable.",
    },
    ("POST", "/api/v1/scenes/{scene_id}/terrain-water"): {
        401: "Owner authentication failed.",
        404: "Scene not found.",
        409: "Scene revision changed; reload and retry.",
        422: "Invalid PNG heightmap or splatmap payload.",
    },
    ("POST", "/api/v1/scenes/{scene_id}/glb"): {
        401: "Owner authentication failed.",
        404: "Scene not found.",
        409: "Scene revision changed; reload and retry.",
        413: "GLB exceeds configured size or quota limit.",
        422: "Invalid GLB 2.0 payload.",
        503: "Scene Pack validator is unavailable.",
    },
    ("PUT", "/api/v1/scenes/{scene_id}/assets/{asset_path}"): {
        400: "Asset path or media type is invalid.",
        401: "Owner authentication failed.",
        404: "Scene not found.",
        413: "Asset exceeds the configured upload or owner quota limit.",
        503: "A required upload or digest-lock service is unavailable.",
    },
    ("POST", "/api/v1/scenes/{scene_id}/revisions"): {
        401: "Owner authentication failed.",
        404: "Scene not found.",
        409: "Scene revision changed; reload and retry.",
        422: "Manifest or referenced asset validation failed.",
        503: "Scene Pack validator or digest-lock service is unavailable.",
    },
    ("GET", "/api/v1/scenes/{scene_id}/revisions"): {
        401: "Owner authentication failed.",
        404: "Scene not found.",
    },
    ("GET", "/api/v1/scenes/{scene_id}/revisions/{from_revision}/compare/{to_revision}"): {
        401: "Owner authentication failed.",
        404: "Scene or revision not found.",
        422: "Two distinct positive revision numbers are required.",
    },
    ("GET", "/api/v1/scenes/{scene_id}/revisions/{revision_number}"): {
        401: "Owner authentication failed.",
        404: "Scene or revision not found.",
    },
    ("POST", "/api/v1/scenes/{scene_id}/revisions/{revision_number}/restore"): {
        401: "Owner authentication failed.",
        404: "Scene or revision not found.",
        409: "Scene revision changed; reload and retry.",
        422: "Historical manifest or asset snapshot is invalid or unavailable.",
        503: "Scene Pack validator or digest-lock service is unavailable.",
    },
    ("POST", "/api/v1/gateways"): {401: "Owner authentication failed."},
    ("GET", "/api/v1/gateways"): {401: "Owner authentication failed."},
    ("POST", "/api/v1/gateways/{gateway_id}/revoke"): {401: "Owner authentication failed.", 404: "Gateway not found."},
    ("POST", "/api/v1/gateways/{gateway_id}/rotate"): {401: "Owner authentication failed.", 404: "Gateway not found or revoked."},
    ("GET", "/api/v1/scenes/{scene_id}/pack"): {
        401: "Owner authentication failed.",
        404: "Scene or revision not found.",
        422: "Scene has no valid revision or referenced asset is missing.",
        503: "Scene Pack library is unavailable.",
    },
    ("POST", "/api/v1/packs/import"): {
        401: "Owner authentication failed.",
        413: "Scene Pack archive or asset exceeds configured size or quota limit.",
        422: "Invalid Scene Pack archive or manifest.",
        503: "Scene Pack library is unavailable.",
    },
    ("GET", "/api/v1/bindings"): {401: "Owner authentication failed."},
    ("POST", "/api/v1/bindings"): {401: "Owner authentication failed.", 404: "Gateway or Scene not found, or Gateway revoked."},
    ("PATCH", "/api/v1/bindings/{binding_id}"): {401: "Owner authentication failed.", 404: "Binding not found."},
    ("DELETE", "/api/v1/bindings/{binding_id}"): {401: "Owner authentication failed.", 404: "Binding not found."},
    ("POST", "/api/v1/sl/region-presence"): {
        401: "Gateway authentication failed.",
        404: "No eligible published Scene mapping exists.",
        429: "Gateway or avatar rate limit exceeded.",
        503: "Distributed rate limiting service is unavailable.",
    },
    ("GET", "/api/v1/preview/{ticket}"): {
        404: "Ticket, Gateway, Scene, or revision is invalid or unavailable.",
    },
    ("GET", "/api/v1/delivery/assets/{grant}"): {
        404: "Asset grant is invalid, expired, revoked, or no longer in scope.",
    },
    ("GET", "/api/health/ready"): {503: "A required readiness dependency is unavailable."},
    ("POST", "/api/v1/admin/viewer-sessions"): {
        401: "Invalid provisioning credential.",
        422: "Invalid avatar UUID/username or TTL out of range.",
        503: "Credential provisioning is not configured.",
    },
    ("GET", "/api/v1/admin/viewer-sessions"): {
        401: "Invalid provisioning credential.",
        503: "Credential provisioning is not configured.",
    },
    ("POST", "/api/v1/admin/viewer-sessions/{session_id}/revoke"): {
        401: "Invalid provisioning credential.",
        404: "Viewer session not found.",
        503: "Credential provisioning is not configured.",
    },
    ("GET", "/api/v1/viewer/session"): {401: "Viewer session missing, invalid, revoked or expired."},
    ("POST", "/api/v1/viewer/session/sign-out"): {401: "Viewer session missing, invalid, revoked or expired."},
    ("POST", "/api/v1/stream/sessions"): {401: "Owner authentication failed."},
    ("GET", "/api/v1/stream/sessions"): {401: "Owner authentication failed."},
    ("GET", "/api/v1/stream/sessions/{session_id}"): {401: "Owner authentication failed.", 404: "Stream session not found."},
    ("POST", "/api/v1/stream/sessions/{session_id}/view-tickets"): {
        401: "Owner or publisher authentication failed.",
        404: "Stream session not found.",
        409: "Stream session has ended.",
    },
    ("POST", "/api/v1/stream/tickets/{ticket}/redeem"): {
        404: "Ticket is invalid, expired, revoked, or already redeemed.",
        410: "Stream session has ended.",
    },
    ("POST", "/api/v1/stream/sessions/{session_id}/revoke-viewers"): {
        401: "Owner or publisher authentication failed.",
        404: "Stream session not found.",
        409: "Stream session has ended.",
    },
    ("POST", "/api/v1/stream/sessions/{session_id}/close"): {
        401: "Owner or publisher authentication failed.",
        404: "Stream session not found.",
    },
}


def _add_openapi_error_descriptions() -> None:
    schema = app.openapi()
    for (method, path), failures in OPENAPI_ERROR_RESPONSES.items():
        operation = schema.get("paths", {}).get(path, {}).get(method.lower())
        if operation is None:
            raise RuntimeError(f"OpenAPI operation missing while documenting errors: {method} {path}")
        responses = operation.setdefault("responses", {})
        for code, description in failures.items():
            response = responses.setdefault(str(code), {"description": description})
            response["description"] = description



app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ALLOWED_ORIGINS,
    # Viewer uses explicit API headers, not cross-origin cookies.
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=[
        "Authorization",
        "Content-Type",
        "X-API-Key",
        "X-InRealm-Gateway",
        "X-InRealm-Provisioning-Key",
        "X-InRealm-Viewer-Session",
        "X-InRealm-Stream-Publisher",
    ],
)

app.include_router(owners.router)
app.include_router(scenes.router)
app.include_router(gateways.router)
app.include_router(sl.router)
app.include_router(inrealm.router)
app.include_router(preview.router)
app.include_router(packs.router)
app.include_router(deployments.router)
app.include_router(streams.router)
app.include_router(viewer_sessions.router)



@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):
    from fastapi import HTTPException as FastAPIHTTPException
    from fastapi.exception_handlers import http_exception_handler

    if isinstance(exc, FastAPIHTTPException):
        return await http_exception_handler(request, exc)
    return JSONResponse(
        status_code=500,
        content=ErrorEnvelope(
            error=ErrorBody(code="internal_error", message="Temporary server failure")
        ).model_dump(),
    )


@app.exception_handler(DigestLockUnavailable)
async def digest_lock_unavailable(request: Request, exc: DigestLockUnavailable):
    return JSONResponse(
        status_code=503,
        headers={"Retry-After": "1"},
        content=ErrorEnvelope(
            error=ErrorBody(
                code="digest_lock_unavailable",
                message="Asset is busy; retry the request shortly",
            )
        ).model_dump(),
    )


@app.on_event("startup")
async def on_startup() -> None:
    init_db()
    from .services.stream_signaling import start_signaling_hub
    from .services.stream_lifecycle import run_stream_expiry_sweeper

    await start_signaling_hub()
    app.state.stream_expiry_stop = asyncio.Event()
    app.state.stream_expiry_task = asyncio.create_task(
        run_stream_expiry_sweeper(app.state.stream_expiry_stop),
        name="inrealm-stream-expiry-sweeper",
    )


@app.on_event("shutdown")
async def on_shutdown() -> None:
    from .services.stream_signaling import stop_signaling_hub

    stop_event = getattr(app.state, "stream_expiry_stop", None)
    task = getattr(app.state, "stream_expiry_task", None)
    if stop_event is not None:
        stop_event.set()
    if task is not None:
        await task
    await stop_signaling_hub()


@app.get("/api/health/live")
@app.get("/api/health")
def health_live() -> dict:
    """Liveness only: confirms the API process can answer requests."""
    return {"status": "ok", "service": "inrealm2-cloud"}


@app.get("/api/health/ready")
def health_ready() -> dict:
    """Readiness: verify the database and configured distributed limiter."""
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Database is unavailable",
        ) from exc

    checks = {"database": "ok"}
    if REDIS_URL:
        try:
            client = _get_redis()
            if client is None or not client.ping():
                raise RuntimeError("Redis ping did not succeed")
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail="Rate limiting service is unavailable",
            ) from exc
        checks["redis"] = "ok"
    else:
        checks["redis"] = "not_configured"

    return {"status": "ready", "service": "inrealm2-cloud", "checks": checks}


@app.get("/preview/{ticket}", include_in_schema=False)
def preview_redirect(ticket: str):
    return RedirectResponse(url=f"{PUBLIC_VIEWER_BASE_URL}/preview/{ticket}", status_code=307)


@app.get("/")
def root():
    return {
        "name": "InRealm2 Cloud API",
        "docs": "/docs",
        "health": "/api/health",
        "readiness": "/api/health/ready",
        "viewer": "separately hosted client",
    }


# Run only after every router and health endpoint has been registered.
_add_openapi_error_descriptions()
