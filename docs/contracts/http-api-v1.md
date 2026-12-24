# InRealm2 HTTP API Contract v1

Status: implementation-aligned contract for the Cloud migration branch. The Cloud route handlers and Pydantic schemas in this repository remain the executable source of truth. This document records the endpoints currently implemented; it is not a promise that every future Viewer/editor feature already exists.

Base path: `/api/v1`  
Transport: HTTPS in deployed environments. JSON request/response bodies unless the endpoint is a multipart upload or raw asset response.

## 1. Authentication and trust boundaries

| Credential | Header | Used by | Storage / handling |
|---|---|---|---|
| Owner API key | `X-API-Key` or `Authorization: Bearer <key>` | Owner Console / trusted owner clients | Cloud stores token hash; never embed in public Viewer |
| Provisioning key | `X-InRealm-Provisioning-Key` | Administrative provisioning service only | Cloud configuration secret; never send to browser Viewer or Owner Console |
| Gateway token | `X-InRealm-Gateway` | SL region gateway | Cloud stores token hash; reveal only once on gateway creation |
| Preview ticket | URL path `/api/v1/preview/{ticket}` | Public Viewer | Opaque, short-lived, single-use; do not log or persist |
| Asset grant | Bearer token in Cloud-issued delivery URL | Public Viewer | Opaque, short-lived, scoped to one revision/path/digest; do not log or persist |

Owner credentials are tenant-scoped. Cloud must verify that the referenced Scene and Gateway belong to the authenticated owner. A browser must never be treated as the authorization authority.

## 2. Endpoint inventory

| Method and path | Auth | Request | Success response | Purpose |
|---|---|---|---|---|
| `POST /api/v1/admin/owners` | Provisioning | `OwnerCredentialCreate` JSON | 201 `OwnerCredentialOut` | Issue an owner API key; raw key returned once |
| `POST /api/v1/admin/owners/{credential_id}/revoke` | Provisioning | No body | 200 `OwnerCredentialRevokeOut` | Revoke an owner credential |
| `POST /api/v1/scenes` | Owner | `SceneCreate` JSON | 201 `SceneOut` | Create a Scene |
| `GET /api/v1/scenes` | Owner | None | 200 array of `SceneOut` | List caller's Scenes |
| `GET /api/v1/scenes/{scene_id}` | Owner | None | 200 `SceneOut` | Read one owned Scene |
| `PATCH /api/v1/scenes/{scene_id}` | Owner | `SceneUpdate` JSON | 200 `SceneOut` | Update title, description, visibility or status |
| `POST /api/v1/scenes/{scene_id}/duplicate` | Owner | No body | 201 `SceneOut` | Duplicate Scene and its current immutable revision/assets |
| `GET /api/v1/scenes/{scene_id}/assets` | Owner | None | 200 `SceneAssetInventoryOut` | List Scene assets and immutable revision references; read-only |
| `PUT /api/v1/scenes/{scene_id}/assets/{asset_path}` | Owner | Multipart field `file` | 200 JSON asset metadata | Upload/replace one Scene asset per request at a normalized relative path; clients may sequence multiple requests |
| `POST /api/v1/scenes/{scene_id}/revisions` | Owner | `RevisionCreate` JSON | 201 `RevisionOut` | Validate manifest and create immutable revision |
| `GET /api/v1/scenes/{scene_id}/revisions` | Owner | None | 200 array of `RevisionOut` | List immutable revision history, newest first |
| `GET /api/v1/scenes/{scene_id}/revisions/{revision_number}` | Owner | None | 200 `RevisionOut` | Read an immutable revision |
| `GET /api/v1/scenes/{scene_id}/revisions/{from_revision}/compare/{to_revision}` | Owner | None | 200 `RevisionCompareOut` | Compare manifest paths and immutable asset digests |
| `POST /api/v1/scenes/{scene_id}/revisions/{revision_number}/restore` | Owner | No body | 201 `RevisionOut` | Restore a historical revision by creating a new immutable revision |
| `POST /api/v1/gateways` | Owner | `GatewayCreate` JSON | 201 `GatewayOut` | Create gateway; token appears only in this response |
| `GET /api/v1/gateways` | Owner | None | 200 array of `GatewayOut` | List owned gateways; token is null |
| `POST /api/v1/gateways/{gateway_id}/revoke` | Owner | No body | 200 `GatewayOut` | Revoke gateway; token is null |
| `POST /api/v1/gateways/{gateway_id}/rotate` | Owner | No body | 200 `GatewayOut` | Rotate gateway token in-place; new token shown once |
| `GET /api/v1/scenes/{scene_id}/pack` | Owner | Optional `?revision_number=N` | 200 `.inrealm` ZIP | Export immutable Scene revision as self-contained Scene Pack |
| `POST /api/v1/packs/import` | Owner | Multipart field `file` | 201 `ScenePackImportOut` | Validate and import `.inrealm` Scene Pack as a new draft Scene |
| `POST /api/v1/bindings` | Owner | `BindingCreate` JSON | 201 `BindingOut` | Bind an owned gateway to an owned Scene |
| `GET /api/v1/bindings` | Owner | None | 200 array of `BindingOut` | List bindings for owned gateways |
| `PATCH /api/v1/bindings/{binding_id}` | Owner | `BindingUpdate` JSON | 200 `BindingOut` | Update region identity (`region_name`, `region_corner`) or `enabled` state |
| `DELETE /api/v1/bindings/{binding_id}` | Owner | No body | 204 empty | Delete an owned binding |
| `POST /api/v1/sl/region-presence` | Gateway | `RegionPresenceRequest` JSON | 200 `RegionPresenceResponse` | Resolve region binding and issue Viewer handoff URL |
| `GET /api/v1/preview/{ticket}` | One-time ticket | None | 200 `PreviewBootstrap` | Redeem ticket and issue asset grants |
| `GET /api/v1/delivery/assets/{grant}` | Asset grant | None | 200 raw bytes | Deliver exact authorized asset bytes |
| `POST /api/v1/stream/sessions` | Owner | `StreamSessionCreate` JSON | 201 `StreamSessionCreated` | Create a Mobile Web Stream session; `publisher_token` returned once |
| `GET /api/v1/stream/sessions` | Owner | None | 200 `StreamSessionOut[]` | List caller's stream sessions |
| `GET /api/v1/stream/sessions/{session_id}` | Owner | None | 200 `StreamSessionOut` | Read stream session status and live watcher count |
| `POST /api/v1/stream/sessions/{session_id}/view-tickets` | Owner or Publisher | None | 201 `StreamViewTicketOut` | Issue one-shot watch link (`<viewer>/watch/#t=<ticket>`) |
| `POST /api/v1/stream/tickets/{ticket}/redeem` | View ticket | None | 200 `StreamRedeemOut` | Exchange ticket for short-lived view credential + signaling config |
| `POST /api/v1/stream/sessions/{session_id}/revoke-viewers` | Owner or Publisher | None | 200 `StreamRevokeOut` | Revoke tickets/credentials and disconnect watchers |
| `POST /api/v1/stream/sessions/{session_id}/close` | Owner or Publisher | None | 200 `StreamSessionOut` | End the session and disconnect everyone |
| `WS /api/v1/stream/sessions/{session_id}/signal` | `hello` message | Companion envelope JSON | Companion envelope JSON | WebRTC signaling relay (see mobile-web-stream-gateway-v1.md) |
| `GET /api/health/live` | Public | None | Health response | Process liveness |
| `GET /api/health/ready` | Public | None | Readiness response | Dependency readiness |
| `GET /preview/{ticket}` | Public ticket URL | None | Redirect | Redirect visitor to separately hosted Viewer |

This inventory is based on the current route modules. Exact validation details and response fields are defined below and in `backend/app/schemas.py`. FastAPI's generated OpenAPI document at `/openapi.json` is the machine-readable runtime reference.

## 3. Core request and response schemas

### 3.1 Owner provisioning

`OwnerCredentialCreate`:
- `owner_id`: string, 3–128 characters; starts with alphanumeric and then permits alphanumeric, underscore, dot, colon, at-sign and hyphen.
- `label`: optional string, default empty, max 160 characters.

`OwnerCredentialOut`:
- `credential_id`, `owner_id`, `api_key`, `created_at`.
- `api_key` is shown only on creation. Store it securely; Cloud persists its hash.

`OwnerCredentialRevokeOut`: `credential_id`, `revoked`, `revoked_at`.

### 3.2 Scene

`SceneCreate`:
- `title`: required string, 1–160 characters.
- `description`: optional string, default empty, max 4000 characters.
- `visibility`: `private` (default), `unlisted` or `public`.

`SceneUpdate`: any subset of `title`, `description`, `visibility`, `status`; title is 1–160 characters when supplied, description max 4000, visibility is `private|unlisted|public`, status is `draft|published`.

`SceneOut`: `id`, `owner_id`, `title`, `description`, `visibility`, `status`, `current_revision`, nullable `source_scene_id`, `created_at`, `updated_at`.

### 3.3 Revision

`RevisionCreate`: JSON object with required `manifest` object.

`RevisionOut`: `scene_id`, `revision_number`, `manifest` object, `created_at`.

`RevisionCompareOut`: `scene_id`, `from_revision`, `to_revision`, `manifest_changed_paths` (JSON Pointer paths), and `assets_added`, `assets_removed`, `assets_changed` arrays. Each asset change includes the logical `path` and applicable `from_sha256` / `to_sha256`. Object members are compared recursively; arrays are reported as one changed JSON Pointer path to avoid implying semantic ordering rules that the manifest schema does not define. The comparison is read-only and tenant-scoped.

The manifest is validated by the shared Scene Pack v1 validator. Every referenced asset must exist for the Scene. Model assets are additionally checked for self-contained glTF/GLB content at revision creation. The revision stores an immutable manifest and immutable path-to-digest asset links. `GET /scenes/{scene_id}/revisions` returns the history newest first. Restore never rewrites or moves the current revision pointer backwards: it validates the selected historical manifest and its exact immutable asset snapshot, confirms referenced bytes still exist (and revalidates model payloads), then creates a new revision number with copied historical digest links. For example, restoring revision 2 when the current revision is 5 creates revision 6; revisions 2–5 remain unchanged. A missing/corrupt historical asset prevents restore.

### 3.4 Asset inventory

`GET /scenes/{scene_id}/assets` returns an owner-scoped, read-only inventory. Each entry includes the logical path, SHA-256 digest, byte size, media type, nullable upload timestamp, the revision numbers that reference that exact path/digest pair, and a `current_revision_referenced` flag. The response also reports total, referenced and unreferenced asset counts, the current revision number, and a `manifest_references` entry for every path declared by the current Scene Pack manifest. Each Manifest reference reports its current immutable revision link and matching upload metadata presence. `manifest_missing_revision_links`, `manifest_missing_metadata_assets` and `manifest_validation_error` expose database/manifest reconciliation findings.

The inventory is the union of uploaded `Asset` metadata and immutable `RevisionAsset` links. This means a historical revision link remains visible even if its corresponding upload metadata row is absent. An asset is considered referenced if at least one immutable revision link points to the exact digest. `current_revision_referenced` identifies an exact path/digest pair used by the current revision. `manifest_references` lists each asset path declared by the current Scene Pack manifest and reports whether the current revision has a matching immutable link and whether matching upload metadata exists. `manifest_missing_revision_links` and `manifest_missing_metadata_assets` are database reconciliation diagnostics, not object-store integrity claims. An upload not yet included in any revision is reported as unreferenced; this is informational only and does not mean its object is safe to delete.

The endpoint deliberately does not claim that the object-store bytes currently exist or pass digest verification. Use the separate read-only blob audit/reconciliation tools for storage-integrity status. No asset-delete endpoint is provided: historical revisions may still depend on a digest even when the current manifest no longer references it.

### 3.5 Asset upload

Request is `multipart/form-data` with one file field named `file`. The asset path is part of the URL. The server:
- rejects absolute paths, backslashes, NUL, empty segments, `.` and `..`;
- bounds reads by the configured maximum asset size;
- normalizes and validates media type;
- calculates SHA-256 and stores content-addressed bytes;
- registers owner quota and durable upload intent;
- returns `scene_id`, `asset_path`, `sha256`, `size_bytes`, `media_type`.

Do not assume a successful upload automatically publishes a revision. Upload and immutable revision creation are separate calls.

### 3.6 Gateway and binding

`GatewayCreate`: `label` optional, default empty, max 160 characters.

`GatewayOut`: `id`, `label`, nullable `token`, `revoked`, `created_at`. The token is returned only by create; list/revoke responses contain null token.

`BindingCreate`: `gateway_id`, `scene_id`, `region_name` (default empty), `region_corner` (default empty), `enabled` (default true).

`BindingUpdate`: required boolean `enabled`; this endpoint intentionally changes only activation state, not the Gateway, Scene or region identity.

`BindingOut`: `id`, `gateway_id`, `scene_id`, `region_name`, `region_corner`, `enabled`.

`PATCH /bindings/{binding_id}` and `DELETE /bindings/{binding_id}` resolve ownership through the associated Gateway and return 404 for both missing and foreign-tenant bindings. Disabling a binding prevents future SL presence handoffs but does not revoke already-issued preview tickets or asset grants; those remain governed by their normal expiry and Gateway/Scene authorization checks. Deleting a binding has the same forward-only effect. Revoke the Gateway when immediate invalidation of its outstanding tickets and grants is required.

The current region matcher considers only enabled bindings for the authenticated Gateway. A non-empty `region_name` must match the request's region name case-insensitively after trimming whitespace; an empty name is a wildcard. A non-empty `region_corner` must match the request corner; an empty corner is a wildcard. Vector-like corners such as `<x,y,z>` are parsed numerically and rounded to three decimal places before comparison. If multiple bindings match, the most specific match (name plus corner before name-only before fully wildcard) wins; ties use the greatest binding ID. Prefer explicit name and corner values for production SL mappings rather than wildcard bindings.

### 3.7 SL region presence

`RegionPresenceRequest`:
- `region_name`: string.
- `region_corner`: string.
- `gateway_owner_id`: string.
- `avatar_id`: string.

Authentication uses `X-InRealm-Gateway`. The authenticated Gateway identity comes from the credential, not from caller-supplied owner data. The current handler does not use `gateway_owner_id` as an authorization input; it enforces tenant consistency by checking that the selected Scene's `owner_id` equals the authenticated Gateway's `owner_id`. It resolves an enabled region binding, requires a published Scene with `unlisted` or `public` visibility and a current revision (`current_revision >= 1`), then creates a short-lived one-time ticket.

`RegionPresenceResponse`: `avatar_id`, `url` (Viewer handoff URL).

The avatar identifier is hashed for rate-limit scoping and ticket persistence; it is not an owner credential. The response echoes the supplied avatar ID for gateway-side correlation.

### 3.8 Preview bootstrap

`PreviewBootstrap`:
- `scene_id`
- `revision_number`
- `title`
- `manifest`
- `assets[]`: each entry is a typed `AssetGrantOut` with required `path`, 64-character lowercase hexadecimal `sha256`, `url`, and `media_type`.

Ticket redemption is single-use and re-checks that the Scene is still published and has `unlisted` or `public` visibility. A ticket is not a permanent share permission.

### 3.9 Asset delivery

Returns raw bytes, not JSON. Response headers include:
- `Cache-Control: private, no-store`
- `X-Asset-Path`
- `X-Asset-SHA256`
- `X-Content-Type-Options: nosniff`
- media type from the immutable revision asset reference.

The Cloud checks grant expiry, gateway revocation, Scene publication/visibility and the exact immutable revision/path/digest reference before serving bytes.

## 4. Error and retry behavior

The current application uses FastAPI/Pydantic validation and explicit HTTP exceptions. Clients must handle non-2xx responses and must not assume every error response uses the `ErrorEnvelope` schema: the endpoint handlers currently return FastAPI `detail` errors for many failures.

Common explicit statuses include:
- `400`: invalid asset path or media type.
- `401`: missing/invalid owner, provisioning or gateway credential.
- `404`: missing/foreign resource, invalid/expired ticket or grant, revoked gateway, private/unpublished preview.
- `413`: asset exceeds configured upload limit or owner quota.
- `422`: request/schema validation failure, invalid manifest or missing referenced asset.
- `503`: provisioning not configured, required service unavailable, or digest-lock/validator availability failure.
- `409`: optimistic revision conflict; reload Scene and retry revision creation.

The precise response body and any `Retry-After` header depend on the failure path. Clients should display safe error text, preserve user input, and retry only transient failures. The generated OpenAPI document now records route-specific error status codes and descriptions for authentication, missing resources, upload limits, revision conflicts, rate limits and readiness failures. These descriptions intentionally do not claim a single shared error-body schema: ordinary `HTTPException` responses use FastAPI's `detail` shape, while selected infrastructure failures use `ErrorEnvelope`. Do not blindly retry one-time preview-ticket redemption: a successful redemption consumes the ticket even if the browser loses the response. Request a fresh handoff from the SL gateway when necessary. Asset-grant GETs are retryable until expiry, subject to the grant remaining valid.

## 5. Viewer integration contract

The public Viewer currently calls only:
1. `GET /api/v1/preview/{ticket}`
2. `GET /api/v1/delivery/assets/{grant}` for each returned asset.

It must:
- read the Cloud origin from public Viewer configuration;
- accept only asset URLs whose origin matches that configured Cloud origin and whose path is the asset-delivery route;
- reject embedded URL credentials, query strings, fragments and redirects;
- download bytes without caching and verify SHA-256 before decoding;
- never send Owner, Provisioning or Gateway credentials.

The Owner Console calls owner-authenticated Scene/Gateway/Binding endpoints and is a separate application surface. The SL LSL gateway calls the region-presence endpoint using its gateway credential.

The generated OpenAPI document represents Owner API-key and Bearer authentication as alternative security schemes, and provisioning/gateway credentials as separate header security schemes. Preview tickets and asset grants remain path-scoped bearer capabilities rather than reusable API-wide credentials.

See the [Viewer developer guide](https://github.com/danggiatri6-spec/inrealm2/blob/fix/viewer-cloud-api-origin/docs/viewer/developer-guide.md) and [Owner Console guide](https://github.com/danggiatri6-spec/inrealm2/blob/fix/viewer-cloud-api-origin/docs/development/owner-console-guide.md).

## 6. Compatibility and change policy

- This document describes the current v1 implementation, not an unversioned promise of future behavior.
- Breaking changes require an explicit versioning/deprecation decision and coordinated Viewer/Owner/LSL updates.
- Any route, schema, auth, visibility, ticket, grant, manifest or error behavior change must update this contract and its tests in the same pull request.
- Prefer contract tests that exercise real HTTP requests over tests that only inspect helper functions.
- The OpenAPI schema is generated from the running application; keep operation summaries, tags and response declarations accurate.
- Do not add owner credential endpoints to public Viewer flows.
- Do not describe editing, avatar runtime, locomotion, multiplayer or standalone-world APIs as available until implemented and tested.

## 7. Known contract follow-ups

The current implementation/documentation still needs:
- a generated, versioned OpenAPI artifact and CI drift check;
- stable machine-readable error codes/request IDs across all exception paths (the `ErrorEnvelope` schema exists but is not yet uniformly emitted);
- explicit pagination and filtering conventions for growing owner lists;
- a richer visual revision diff and a dedicated restore preview/confirmation UI;
- an owner-facing API for editing binding region identity and gateway token rotation; enable/disable and deletion are now implemented.
- browser E2E tests against independently deployed HTTPS Viewer and Cloud origins.

## 8. Machine-readable contract and drift control

FastAPI serves the live OpenAPI document at `/openapi.json` (Swagger UI is at `/docs`). To export the implementation's current schema into the versioned repository artifact, run from the repository root after installing `backend/requirements.txt`:

```bash
python scripts/export_openapi.py
```

This writes `docs/contracts/openapi-v1.json` using stable JSON formatting. CI exports the live schema as a 14-day workflow artifact and checks all 19 documented API route paths plus the four authentication security schemes and their per-operation assignments with `scripts/check_openapi_surface.py`. To verify a checked-in artifact against the current route and Pydantic schema definitions once the generated JSON is committed, run:

```bash
python scripts/export_openapi.py --check
```

The check exits non-zero if the artifact is missing or stale. Regenerate and review the JSON whenever a route, request/response schema, authentication declaration, or documented status code changes. Do not hand-edit the generated JSON. The Markdown contract remains the human-readable explanation of security semantics and client behavior; the generated OpenAPI file is the machine-readable description of the FastAPI surface. Neither replaces integration tests.
