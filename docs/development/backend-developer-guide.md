# Cloud Backend Developer Guide

Status: describes the FastAPI implementation on `migration/backend-import`. This guide is not a production-readiness declaration.

## 1. Responsibility and boundary

The Cloud service is the authority for:
- owner and gateway credential issuance, hashing, authorization and revocation;
- Scene ownership, visibility, publication state, immutable revision history and safe restore-as-new-revision;
- asset upload, content addressing, quota accounting and private object storage;
- preview-ticket redemption and short-lived asset-grant authorization;
- SL region-presence handoff and rate limiting;
- persistence, schema migrations, health/readiness and maintenance/audit tasks.

The Owner Console can use the read-only `GET /api/v1/scenes/{scene_id}/assets` inventory to show uploaded content, historical revision references, and current Manifest reconciliation. The endpoint compares the current Manifest's referenced paths with the current immutable `RevisionAsset` links and matching `Asset` metadata. Missing revision links and missing metadata are reported separately. It must not infer object-store integrity from that metadata response; storage presence and digest verification belong to the blob audit/reconciliation services. No asset deletion is exposed while immutable revision references remain a retention constraint.

The Viewer is a separate public client. It receives only a one-time visitor ticket and the exact asset grants authorized for that preview. It must never receive owner/provisioning/gateway credentials. The LSL script is a gateway client; it is not the authority for Scene ownership or visitor authorization.

## 2. Runtime composition

| Layer | Location | Responsibility |
|---|---|---|
| FastAPI entry point | `backend/app/main.py` | Router registration, CORS, error handling, health/readiness and preview redirect |
| Configuration | `backend/app/config.py` | Environment parsing and production fail-fast checks |
| Database | `backend/app/database.py` | SQLAlchemy engine/session; development-only automatic table creation |
| ORM | `backend/app/models.py` | Owners, Scenes, revisions, asset references, gateways, tickets, grants, quota and upload intents |
| Authentication | `backend/app/security.py` | Opaque token generation, SHA-256 token hashing, constant-time checks, owner/gateway dependencies |
| HTTP routes | `backend/app/routers/` | Owner provisioning, Scene/assets, gateway/binding, SL presence, preview and delivery |
| Services | `backend/app/services/` | Rate limits, quota ledger, digest locks, upload intents, audits and maintenance |
| Storage | `backend/app/storage.py` | Local development or private S3-compatible content-addressed object access |
| Schema migrations | `alembic/` | Reviewed production database evolution |
| Portable content | `packages/scene_pack/`, `schemas/` | Scene Pack v1 validation and schema |
| Tests | `tests/` | Unit, HTTP E2E, PostgreSQL concurrency, crash-window and security regression coverage |

Production must use PostgreSQL, Redis over TLS and private S3-compatible storage. Local SQLite/filesystem storage and in-memory rate limiting are development/test conveniences only.

## 3. HTTP surface by trust boundary

For the endpoint-by-endpoint method/path/auth/request/response/error reference, use the [HTTP API Contract v1](../contracts/http-api-v1.md). This developer guide explains architecture and flows; the contract is the shared interface reference.


| Route group | Representative routes | Authentication | Responsibility |
|---|---|---|---|
| Owner provisioning | `POST /api/v1/admin/owners`, `POST /api/v1/admin/owners/{credential_id}/revoke` | `X-InRealm-Provisioning-Key` | Issue/revoke per-owner API keys; raw key shown once, hash stored |
| Scene management | `/api/v1/scenes` and nested assets/revisions/duplicate | `X-API-Key` or Bearer owner key | Owner-scoped Scene CRUD, bounded asset upload and immutable revision creation |
| Gateway management | `/api/v1/gateways`, `/api/v1/bindings` | Owner key | Issue/list/revoke gateway credentials; create/list/enable/disable/delete owner-scoped region bindings |
| SL presence | `POST /api/v1/sl/region-presence` | `X-InRealm-Gateway` | Resolve an enabled binding and issue a short-lived visitor preview URL |
| Preview bootstrap | `GET /api/v1/preview/{ticket}` | One-time opaque ticket | Atomically redeem ticket, re-check current Scene visibility/status and issue scoped asset grants |
| Asset delivery | `GET /api/v1/delivery/assets/{grant}` | Short-lived opaque bearer grant | Re-check gateway state, Scene state, immutable revision/path/digest reference before serving bytes |
| Health | `GET /api/health/live`, `GET /api/health/ready` | Public | Liveness and dependency readiness |
| Browser handoff | `GET /preview/{ticket}` | Public ticket URL | Redirect to the separately hosted Viewer |

The route table is intentionally grouped by trust boundary, not a complete generated OpenAPI listing. Use the running FastAPI `/docs` endpoint and route schemas for exact request/response fields.

## 4. Persistent data model

- `OwnerCredential`: owner-scoped API key hash, label and revocation state.
- `Scene`: owner, title, visibility, status and current revision.
- `SceneRevision`: immutable manifest snapshot and revision number.
- `Asset`: Scene/path/content digest metadata, including uploads not yet published in a revision.
- `RevisionAsset`: immutable revision-to-path-to-digest mapping; this is the historical reference that protects old content. The owner-scoped Scene asset inventory merges both tables and reports exact revision references.
- `GatewayCredential` and `RegionBinding`: gateway identity/revocation and owner-managed region-to-Scene mapping. Binding mutations are owner-scoped through the parent Gateway; activation changes affect future presence handoffs, while Gateway revocation is the control that invalidates outstanding tickets and grants.
- `PreviewTicket`: hashed one-time visitor ticket, Scene revision, hashed external avatar identifier, gateway and expiry.
- `AssetGrant`: hashed short-lived bearer grant bound to gateway, Scene, revision, path and digest.
- `OwnerStorageUsage` and `OwnerAssetBlob`: per-owner logical quota accounting; identical digests are charged once per owner.
- `BlobUploadIntent`: durable upload crash-window state, with `pending`, `stored`, `committed` and `failed` states.

Never treat the mutable current `Asset` table as the only reference source: immutable `RevisionAsset` rows preserve historical content requirements.

## 5. Critical request and transaction flows

### 5.1 Owner upload

1. Authenticate the owner and verify the Scene belongs to that owner.
2. Validate the normalized relative path and media type.
3. Read at most configured maximum plus one byte; reject oversized uploads before quota registration or storage writes.
4. Compute SHA-256 and acquire the dedicated digest lock.
5. Commit a durable upload intent before object-store I/O.
6. Register the asset and owner quota ledger, write content-addressed bytes, and verify the returned digest.
7. Commit Asset/quota references and the `stored` intent together; finalize the intent as `committed`.
8. On an interrupted write/commit, retain enough intent evidence for read-only reconciliation. Do not delete blobs in the upload request's exception handler.

### 5.2 Revision creation

1. Authenticate owner and resolve Scene ownership.
2. Validate the complete manifest through the shared Scene Pack validator; fail closed if the validator is unavailable.
3. Resolve every manifest asset path to an uploaded Asset and verify the bytes required by model validation.
4. Acquire sorted digest locks for all referenced digests.
5. Claim the next revision with compare-and-swap on `Scene.current_revision`.
6. Store an immutable manifest and RevisionAsset snapshot, then commit.

### 5.3 Revision history and restore

- `GET /api/v1/scenes/{scene_id}/revisions` returns immutable revisions newest first and is scoped to the owning tenant.
- `POST /api/v1/scenes/{scene_id}/revisions/{revision_number}/restore` does not mutate an old revision or decrement `Scene.current_revision`. It validates the historical manifest, requires an exact match between manifest asset paths and the selected revision's immutable `RevisionAsset` snapshot, verifies stored objects (and model payloads), acquires digest locks, and claims the next revision number with the same compare-and-swap discipline as normal publishing.
- The restore operation copies the historical path/digest/media metadata into a brand-new `SceneRevision`. If a historical object is missing or corrupt, restoration fails closed; it must never silently substitute the latest upload at the same logical path.

- `GET /api/v1/scenes/{scene_id}/revisions/{from_revision}/compare/{to_revision}` returns a read-only comparison: recursively changed JSON Pointer paths for object members plus added, removed and digest-changed asset paths. Arrays are reported as changed at their containing JSON Pointer path; the endpoint does not attempt a semantic array diff. The comparison is scoped to the owning tenant.

### 5.4 SL visitor handoff and preview

1. Gateway sends `POST /api/v1/sl/region-presence` with its gateway credential.
2. Cloud applies aggregate gateway and per-avatar rate limits, resolves the enabled binding, verifies gateway/Scene ownership, and requires a published, unlisted/public Scene with a current revision.
3. Cloud stores only a hash of the external avatar identifier and a hash of the opaque one-time ticket.
4. Viewer calls the preview bootstrap endpoint. Cloud atomically redeems the ticket and rechecks gateway, publication and visibility state.
5. Cloud issues short-lived asset grants bound to exact revision/path/digest.
6. Every asset delivery rechecks gateway revocation, grant expiry, Scene publication/visibility and the immutable revision reference before reading object storage.

A gateway revoke invalidates outstanding preview tickets and grants. An asset grant is a bearer URL: do not log or disclose it. A downloaded copy cannot be recalled by revoking the grant.

## 6. Concurrency and storage safety rules

- Use the digest-lock service for operations that can create/remove references or write the same content digest. Acquire multiple digests in deterministic sorted order.
- Keep the dedicated PostgreSQL advisory-lock connection alive until unlock; do not accidentally hold the advisory lock on a request Session connection that may be returned to the pool.
- Use PostgreSQL row locking/CAS where correctness depends on concurrent owner quota, revision allocation, preview redemption or gateway revocation.
- Keep S3 objects private. Do not turn object keys into public URLs.
- Blob audit and orphan-candidate review are read-only. A missing object, corrupt object, stale intent or absent current Asset row is not by itself permission to delete bytes.
- `python scripts/audit_asset_integrity.py --offset 0 --limit 1000` performs bounded, read-only byte-level verification for referenced digests across all Owners and Scenes. It distinguishes verified, missing, corrupt and provider-unavailable objects; continue pages while `has_more` is true. It never repairs or deletes objects.
- Run stale-intent and blob audits before any manual cleanup. Preserve immutable RevisionAsset references.
- Ephemeral cleanup currently targets expired PreviewTicket and AssetGrant rows only; schedule and monitor it in production before relying on retention.

See [durable upload and blob collector design](../operations/durable-upload-intents-and-blob-collector-design.md) and [content-addressed blob recovery](../operations/content-addressed-blob-orphan-recovery.md).

## 7. Configuration and schema lifecycle

Important production variables include:
- `INREALM_ENV=production`;
- `INREALM_PROVISIONING_KEY` (minimum 32 characters);
- `INREALM_DATABASE_URL` using `postgresql+psycopg://` with an approved TLS `sslmode`;
- `INREALM_REDIS_URL` using `rediss://`;
- `INREALM_STORAGE_BACKEND=s3`, `INREALM_S3_BUCKET` and optional endpoint/region/prefix;
- `INREALM_PUBLIC_BASE_URL` and `INREALM_VIEWER_BASE_URL`, both HTTPS;
- `INREALM_CORS_ORIGINS` with exact HTTPS origins.

Production startup does not call `create_all`. Apply reviewed migrations with `alembic upgrade head` before starting the new application version. The S3 adapter uses boto3's standard credential provider chain; credentials are not configured in source code. The presence of S3 environment variables does not verify bucket privacy, IAM scope, encryption, versioning, backups, or audit logging. Those are external deployment controls and require the live acceptance drill in [content-addressed blob recovery](../operations/content-addressed-blob-orphan-recovery.md#production-s3-compatible-storage-acceptance-gate). Local development can use `scripts/run_local.sh`; seed data is provided by `scripts/seed_demo.py`. Never reuse the development owner key in production.

Full deployment requirements and remaining gates are in [migration and deployment](../operations/migration-and-deployment.md).

## 8. Tests and change workflow

The suite includes:
- Scene Pack validation tests;
- owner authentication, tenant isolation, gateway and binding security tests, including binding lifecycle and cross-tenant denial;
- revision history, tenant isolation and restore-as-new-revision tests with immutable asset-digest preservation;
- HTTP end-to-end owner → Scene → gateway → upload → revision → publish → presence → preview → asset download flow;
- asset grant expiry/scope/revocation checks;
- PostgreSQL multi-session tests for preview ticket, quota and gateway revocation boundaries;
- digest-lock serialization/deadlock tests;
- upload crash-window and durable-intent tests;
- read-only blob/quota/stale-intent audit tests;
- health, CORS and standalone API smoke tests.

Run the repository CI/test commands from the workflow and migration runbook. PostgreSQL concurrency tests require a real PostgreSQL test service; SQLite tests do not substitute for those guarantees.

For each backend behavior change:
1. update the route/service/model implementation;
2. add a regression test, including a PostgreSQL test when behavior depends on locks or isolation;
3. update the relevant contract or operations guide;
4. verify Alembic upgrade path and rollback/compatibility impact;
5. keep Viewer docs in sync if the visitor bootstrap or asset-delivery contract changes.

## 9. Production acceptance is separate from code completion

A passing test suite is necessary but not sufficient. The current migration still requires real managed-service provisioning, TLS/IAM/bucket policy review, backup/restore drills, connection-pool and load tests, deployed Viewer/Cloud browser integration, LSL gateway integration, security review and rollback validation. Do not delete the old repository's backend implementation until the explicit migration acceptance gates are met.


## Owner-scoped asset integrity audit

The Owner API exposes `POST /api/v1/scenes/{scene_id}/assets/integrity-audit`. Request JSON accepts `offset` (default 0) and `limit` (default 50, maximum 50). The endpoint first resolves the Scene under the authenticated Owner ID, then rate-limits by Owner+Scene and checks a sorted page of distinct SHA-256 values referenced by that Scene's Asset and RevisionAsset rows. It reads actual object bytes through the configured storage adapter and verifies the digest. Results include per-digest paths, referencing revision numbers and one of four states: verified, missing, corrupt, unavailable. The endpoint is read-only; it does not modify the database or storage. Do not interpret unavailable as missing. Use bounded pages for large Scenes.


## Owner-scoped immutable asset repair

The Owner API exposes `POST /api/v1/scenes/{scene_id}/assets/repair/{asset_path}?revision_number=N&sha256=...` as a guarded recovery operation. The request must include the replacement file as multipart field `file`. Cloud verifies that the authenticated Owner owns the Scene and that the exact path + revision number + SHA-256 tuple exists in immutable `RevisionAsset` history. It then checks the uploaded byte count against the historical metadata and recomputes SHA-256 before acquiring the digest lock and writing the content-addressed object. Cloud reads the object back and verifies the exact bytes after the write.

This operation does not create or update `Asset`, `RevisionAsset`, Scene Revision, or quota rows. It cannot repair an arbitrary path or substitute new content into an old revision. A size/hash mismatch is rejected before storage is touched. Repair is rate-limited to two attempts per Owner+Scene per minute. If post-write verification fails, the endpoint returns an error and requires operator investigation; do not treat the write as accepted.

The Owner Console requires an operator to enter the historical path, revision number and expected digest, select the exact file, and confirm the operation. After a successful response it reruns the read-only audit and refreshes the asset inventory. This is not an automated repair queue and it does not authorize deletion of any object.

The regression suite also exercises the repair route through the content-addressed S3 storage adapter using an in-memory S3-compatible test double. This verifies the route-to-adapter put/readback/key flow, but it is not a live AWS S3 or production-compatible object-store acceptance test. Before production use, run a controlled repair-and-readback drill against the configured private bucket with approved test data, IAM permissions, backup/versioning policy and audit logging; record the provider, environment and result. CI success alone must not be reported as proof of a live object-store restore.
