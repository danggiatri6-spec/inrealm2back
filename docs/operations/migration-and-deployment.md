# Cloud Migration and Deployment Boundary

## Repository ownership

- `inrealm2-cloud` is the canonical home for server implementation, persistence, authentication, Scene Pack processing, asset delivery, and the SL region-presence gateway API.
- `inrealm2` remains the public client/protocol repository. It retains the Web Viewer, owner UI, public schemas/contracts, and client integration material until Cloud migration and client cutover are verified.
- Do not delete backend implementation from `inrealm2` until the acceptance gates below are satisfied.

## Runtime boundary

The Cloud service is an API service only. It does not package or serve the Web Viewer or owner UI. The API redirects `/preview/{ticket}` to the separately hosted viewer using `INREALM_VIEWER_BASE_URL`.

| Variable | Purpose |
|---|---|
| `INREALM_PUBLIC_BASE_URL` | Public HTTPS origin of the Cloud API; used for asset-grant URLs returned by preview bootstrap. |
| `INREALM_VIEWER_BASE_URL` | Public HTTPS origin of the independently hosted Viewer; used for SL visitor handoff and preview redirects. |
| `INREALM_CORS_ORIGINS` | Comma-separated exact browser origins allowed to call the API. Use exact origins only; the Viewer API does not require cross-origin cookies. |
| `INREALM_PROVISIONING_KEY` | Privileged server-side key for issuing and revoking owner credentials. Required in production; never expose to browsers. |
| `INREALM_REDIS_URL` | Redis connection URL for shared sliding-window rate limiting. Required in production. |
| `INREALM_DATABASE_URL` | PostgreSQL connection URL using `postgresql+psycopg://`. Required in production. |
| `INREALM_ENV` | Set to `production` for deployed environments; defaults to `development`. |
| `INREALM_DATA_DIR` | Writable persistent data directory for local development storage. |
| `INREALM_STORAGE_BACKEND` | Set to `s3` in production; local filesystem is development/test only. |
| `INREALM_S3_BUCKET` | Private object-storage bucket name; required in production. |
| `INREALM_S3_REGION` | Object-storage region; defaults to `us-east-1`. |
| `INREALM_S3_ENDPOINT_URL` | Optional S3-compatible endpoint for non-AWS providers. |
| `INREALM_S3_PREFIX` | Optional object key prefix; defaults to `inrealm2/assets`. |
| `INREALM_OWNER_STORAGE_QUOTA_BYTES` | Per-owner logical storage quota in bytes; defaults to 10 GiB. Existing usage is backfilled by Alembic. |
| `INREALM_PREVIEW_TICKET_TTL` | Preview ticket lifetime in seconds; defaults to 300. Tickets are single-use. |
| `INREALM_ASSET_GRANT_TTL` | Asset download grant lifetime in seconds; defaults to 300. Grants are short-lived bearer URLs and remain reusable until expiry.

Production deployments must use HTTPS for both public origins, a strong unique provisioning key, PostgreSQL with sslmode=require or stronger, Redis over rediss://, a private S3-compatible object bucket (HTTPS endpoint when custom), backups, and explicit HTTPS CORS origins. Never commit production credentials or customer data.

## Health checks

- `GET /api/health/live` (also retained at `/api/health`) is a liveness probe. It confirms only that the API process can answer requests.
- `GET /api/health/ready` is a readiness probe. It executes a database query and, when Redis is configured, pings Redis. A dependency failure returns HTTP 503.
- Production orchestrators should use readiness for traffic admission and liveness for process restart decisions. Do not expose credentials or connection details in probe responses.

## Owner credential model

Each owner has one or more independent API credentials. The database stores only a SHA-256 token hash, credential ID, owner ID, label, revocation state and timestamps. Owner API requests resolve the caller's `owner_id` from that credential; Scene, Gateway and Binding queries are scoped to this identity.

A privileged server-only `INREALM_PROVISIONING_KEY` protects:

- `POST /api/v1/admin/owners` — issue a new owner credential; raw API key is returned once.
- `POST /api/v1/admin/owners/{credential_id}/revoke` — revoke an individual credential.

The provisioning key must never be sent to a Viewer/browser or stored in client configuration. The legacy shared development key is accepted only outside production.

## Distributed rate limiting

SL region-presence requests use a Redis sorted-set sliding window with an atomic Lua script. All Cloud API instances share the same counter, and Redis failure returns HTTP 503 in production rather than silently disabling throttling. The process-local fallback exists only for development and tests.

## Database and migrations

Production requires PostgreSQL through the psycopg 3 driver. SQLite remains a development/test convenience and is rejected by production configuration. Alembic migrations are applied explicitly during deployment with `alembic upgrade head`; production startup does not silently mutate the schema. The initial revision is a frozen, explicit schema snapshot; future model changes must use new reviewed Alembic revisions and must never rewrite the baseline. CI verifies upgrade, downgrade-to-base, and re-upgrade on SQLite.


## PostgreSQL connection-pool sizing

The Cloud API configures a SQLAlchemy connection pool per application process. Defaults are `INREALM_DB_POOL_SIZE=5`, `INREALM_DB_MAX_OVERFLOW=5`, `INREALM_DB_POOL_TIMEOUT=30` seconds, and `INREALM_DB_POOL_RECYCLE=1800` seconds. These settings apply to PostgreSQL; SQLite retains its dialect defaults. The maximum connections attributable to API workers is approximately `worker_processes × (pool_size + max_overflow)`, plus connections used by migrations, maintenance jobs, monitoring and other services. Set the values against the database provider's connection limit and leave headroom for administration and failover. A pool timeout raises an application-side connection checkout error; it does not increase the database limit. The defaults are conservative starting values, not a production capacity claim: measure concurrent request demand and database limits under load before deployment. Each maintenance/CLI process has its own engine and pool as well.


## Migration inventory

Migrated from `inrealm2`:

- FastAPI application, routers, schemas, models, database and storage.
- Owner/gateway authentication helpers and rate-limit helper.
- Scene Pack library, JSON schema, example pack manifest and unit tests.
- Second Life LSL region gateway script and its API integration document.
- Local run/seed scripts and the existing GitHub Actions workflow.
- Shared API/data contracts.

The web client files are intentionally not migrated as backend code.

## Known limitations — not production-ready

This is a source migration baseline, not a production release. The following require remediation before public deployment:

1. Owner credentials now resolve to separate owner identities, but there is not yet an end-user login, email verification, OAuth/OIDC integration, or self-service credential rotation flow. Owner provisioning remains an operator action.
2. PostgreSQL support, explicit Alembic migrations, configurable per-process connection pools and concurrency tests are present. Managed database provisioning, tested backup/restore drills, load-based pool sizing and a migration rollback strategy remain deployment tasks.
3. Redis-backed rate limiting is implemented, but Redis deployment, TLS/auth configuration, availability and load tests must be completed before production.
4. A private S3-compatible object-storage backend is implemented and required by production configuration, but bucket policy, IAM role/credential provisioning, lifecycle, replication and backup/restore drills remain deployment tasks.
5. Preview-ticket single-use redemption uses an atomic database update and is covered by PostgreSQL two-session race and replay tests. SL gateway tenant ownership is checked at the handoff boundary. A new HTTP end-to-end test now exercises operator owner provisioning, owner-authenticated Scene creation, gateway creation and binding, Scene revision/publish, SL presence handoff, preview-ticket redemption/replay rejection, and owner credential revocation. This is an in-process API integration test against an isolated SQLite database; deployed PostgreSQL/Redis/S3 and real browser/SL end-to-end tests remain open.
6. Upload handling has bounded reads and MIME validation; asset reads verify the content-addressed SHA-256 and maximum size. Per-owner logical storage quotas are enforced transactionally: a digest is charged once per owner across all scenes, and the same physical digest is accounted separately for different owners. PostgreSQL serializes quota decisions with an owner usage-row lock; CI includes a two-session race test proving concurrent uploads cannot exceed the quota. Quota is registered before object-store writes, so an ordinary quota rejection does not create a blob. A process/database failure after the object write but before transaction commit can still leave an unreferenced blob; the read-only orphan audit reports candidates, but no automated deletion/sweeper or object-store lifecycle policy is implemented. Asset/Scene deletion and quota reclamation are also not implemented: replacing an asset path retains old digest rows for revision history, and quota remains charged until a future safe reference-aware garbage-collection workflow is added.
7. CORS and URL origins must be configured for the actual deployed Viewer/API domains.
8. The Viewer must be changed to call the Cloud API origin explicitly and consume absolute asset-grant URLs. A source audit of `inrealm2/main` confirms `web/viewer/index.html` currently calls the relative path `/api/v1/preview/{ticket}`; after Cloud redirects a visitor to a separately hosted Viewer, that request targets the Viewer origin rather than Cloud. The Viewer therefore needs a trusted deployment-time API-base configuration and an explicit CORS-enabled request to the Cloud origin before cutover. A draft source change is tracked in [inrealm2 PR #42](https://github.com/danggiatri6-spec/inrealm2/pull/42); it adds an origin-only meta configuration and cross-origin bootstrap fetch, but the Cloud + Viewer browser flow has not yet been tested against deployed services. The owner helper UI already has an editable API-base field, but it is a local helper and still defaults to the development API URL/key; it must not be exposed as a production credential flow.

## Acceptance gates before deleting backend code from `inrealm2`

- [x] Cloud CI passes for all backend and Scene Pack tests, including Alembic bootstrap. Verified by push workflow run #506 (`48734197634`) on the migration branch; all jobs and steps completed successfully.
- [x] Cloud API starts independently without `web/viewer` or `web/owner` directories. Verified by the standalone Cloud API startup/route-surface test in workflow run #506.
- [ ] Liveness/readiness, owner provisioning/auth/revocation, Scene CRUD, revisions, asset upload/delivery, gateway create/revoke, SL presence handoff, and post-revocation invalidation of previously issued preview tickets and asset grants pass integration tests.
- [ ] PostgreSQL migration, backup/restore and concurrent access tests pass.
- [ ] Redis-backed rate-limit tests pass and production Redis connectivity/load tests are completed.
- [ ] Viewer uses configured HTTPS Cloud API base URL; no dependency on local FastAPI or same-origin relative API paths remains.
- [ ] LSL gateway uses the deployed HTTPS endpoint and a unique revocable gateway token.
- [ ] Private object storage access policy, IAM credentials, lifecycle and backup/restore are verified.
- [ ] Security audit closes the known limitations above or explicitly accepts documented residual risk.
- [ ] Cloud migration is merged and tagged; a rollback point exists.
- [ ] Only then remove migrated backend implementation from `inrealm2`, preserving public contracts, schemas, Viewer and client-facing examples.


## Presence rate-limit scopes

SL region-presence requests are checked against two independent sliding-window scopes in one Redis Lua operation: a gateway-wide ceiling (`INREALM_PRESENCE_RATE`, default 300/minute) and a per-avatar ceiling within that gateway (`INREALM_PRESENCE_AVATAR_RATE`, default 30/minute). The avatar identifier is SHA-256 hashed before it is used in the Redis key. Both keys carry the same gateway hash tag so the multi-key Lua script also works with Redis Cluster slot routing. Both scopes are checked before either counter is incremented; a rejected request does not consume the other scope's quota. The gateway ceiling remains the hard aggregate cap. Tune both values from measured traffic and load tests before production.


## Owner storage quotas

The default owner quota is 10 GiB and can be changed with `INREALM_OWNER_STORAGE_QUOTA_BYTES`. The quota is logical per-owner usage, not physical bucket billing: one SHA-256 digest is counted once for each owner even when linked from multiple scenes or paths; two owners referencing the same content each consume their own logical quota. Alembic migration `0002_owner_asset_quota` backfills existing distinct owner/digest usage before enforcement. Upload registration locks the owner's usage row in PostgreSQL and updates the usage ledger and Asset row in the same transaction. The route checks/registers quota before writing the content-addressed blob, and a quota rejection returns HTTP 413 without invoking object storage. A later process crash or database commit failure can still leave an unreferenced blob; no orphan sweeper is provided yet. There is currently no asset/Scene deletion API or automatic quota reclamation. Replacing an asset path retains the prior digest so immutable revisions remain deliverable; quota is therefore conservative and may not decrease when an asset is replaced. A future reference-aware garbage collector must account for both current Asset rows and immutable RevisionAsset links before releasing a digest or deleting a physical object. Operators should review existing owner usage and set an appropriate quota before deployment; raising the configured quota does not require a schema migration.



## Read-only orphan blob audit

The required review and manual recovery procedure is documented in [Content-addressed blob orphan recovery](content-addressed-blob-orphan-recovery.md). Automated deletion is intentionally disabled: the current upload path has no durable upload-intent state machine or digest-level lock shared with a collector. Never delete a candidate while uploads are active; use the maintenance-window procedure in that runbook.


Run `python scripts/audit_orphan_blobs.py --min-age-hours 24` to produce a JSON report of content-addressed objects older than the safety window that have no matching digest in either the current `assets` table or immutable `revision_assets` table. The command supports local storage and S3-compatible storage, paginates S3 listings, and reports unrecognized key layouts separately. It never deletes or modifies objects. A database query failure aborts the command rather than treating the reference set as empty. For S3, the operator identity running this audit needs `s3:ListBucket` on the configured bucket and `s3:GetObject` is not required; the API runtime identity should not receive bucket-list permission solely for this audit. Review reports manually and retain a safety window before any separately reviewed cleanup design. Current and historical revision references are both protected; object-store noncurrent versions and provider-specific lifecycle behavior are outside this report.


## Ephemeral credential retention

Preview tickets retain only a SHA-256 digest of the external SL avatar identifier, and asset grants are bearer credentials. Both records are now eligible for deletion as soon as their expiry time is reached. Run `python scripts/prune_ephemeral_records.py` as a scheduled Cloud maintenance job (recommended hourly); it deletes only expired rows from `preview_tickets` and `asset_grants`, and does not touch Scene, revision, asset, or quota-ledger data. The cleanup command is safe to rerun. Until the scheduled job is configured, expired rows remain stored even though the API rejects their use.

## Preview and asset-grant security

SL presence issues an opaque preview ticket whose SHA-256 hash is stored in the database. The ticket expires after `INREALM_PREVIEW_TICKET_TTL` (default 300 seconds) and is atomically redeemed once. Redemption returns absolute Cloud asset URLs. Each asset URL is a bearer grant: only its hash is stored, and the grant is scoped to the Scene, immutable revision number, asset path and content digest. It expires after `INREALM_ASSET_GRANT_TTL` (default 300 seconds) and is bound to the Gateway that issued the preview ticket. Unlike preview tickets, asset grants are intentionally reusable during their short lifetime so the Viewer can retry or fetch the same asset more than once; they are not one-time download links. Revoking a Gateway immediately blocks new presence handoffs, prevents its outstanding preview tickets from being redeemed, and invalidates its already-issued asset grants. Asset delivery checks the live Gateway revocation state on every request and serializes authorization against the revocation update. Migration `0003_gateway_bound_asset_grants` deliberately deletes pre-existing asset-grant rows because their issuing Gateway cannot be reconstructed safely; clients must obtain fresh preview tickets after deployment. Treat these URLs as secrets: do not publish them, place them in analytics/referrer logs, or expose them outside the intended preview session. Delivery returns the revision's recorded media type, `X-Content-Type-Options: nosniff`, and `Cache-Control: private, no-store` to prevent ordinary HTTP caches from retaining a grant response after revocation. Production must use HTTPS for both the Viewer and Cloud origins.


## Read-only owner quota-ledger audit

The audit reads current assets, immutable revision assets, owner/digest ledger rows, and owner usage totals in one PostgreSQL `REPEATABLE READ` transaction. This prevents concurrent commits from making the four query results represent different database snapshots. SQLite development runs retain the configured SQLite transaction behavior. The audit is read-only and must be run against the primary database or a transactionally consistent replica.

Run `python scripts/audit_owner_quota.py` against the configured database before and after migrations, restore drills, or any future asset-retention change. The command compares the union of current `assets` and immutable `revision_assets` (joined back to each Scene owner) with `owner_asset_blobs`, then compares each owner's `owner_storage_usage.used_bytes` with the sum of that owner's ledger rows. It reports conflicting sizes for one owner/digest, missing or unexpected ledger rows, size mismatches, missing usage rows, total drift, and owners already over quota.

The command is strictly read-only: it does not repair counters, create ledger rows, delete stale rows, or change object storage. A database query failure aborts the report. Investigate and reconcile any finding using a separately reviewed migration or repair procedure after taking a backup; do not edit quota counters manually while uploads are active. The report checks logical accounting consistency, not whether the underlying S3/local object exists or its bytes match the digest; use the separate blob audit and an object-integrity verification for those questions. The audit is suitable for restored/test databases and can be run against production with a read-only database role that can select the four relevant tables.


## Cross-repository integration audit — 2026-12-11

The following source-level checks were performed against the Viewer PR head and Cloud migration PR head. These are code inspections, not a deployed browser/SL acceptance test.

### Verified integration path

1. The SL gateway posts `region_name`, `region_corner`, `gateway_owner_id` and `avatar_id` to `POST /api/v1/sl/region-presence`, authenticating with `X-InRealm-Gateway`.
2. Cloud derives Gateway identity from that credential, resolves an enabled binding, checks Scene ownership/publication/visibility/current revision, and returns `avatar_id` plus a Viewer URL containing an opaque ticket.
3. The Viewer reads its deployment-time `inrealm-cloud-api-base` meta value and redeems `GET /api/v1/preview/{ticket}` against that Cloud origin.
4. The bootstrap returns `scene_id`, `revision_number`, `title`, `manifest` and absolute asset-grant URLs.
5. The Viewer restricts asset URLs to the configured Cloud origin and delivery path, rejects URL credentials/query/fragment and redirects, uses `cache: no-store`, and verifies SHA-256 before decoding.
6. Cloud re-checks Gateway revocation and immutable revision/path/digest scope on asset delivery. Owner, Provisioning and Gateway credentials are not sent by the public Viewer.

### Outstanding integration risks

- Cloud production configuration now parses `INREALM_PUBLIC_BASE_URL` and `INREALM_VIEWER_BASE_URL` and rejects credentials, non-root paths, queries, fragments, malformed ports and non-HTTPS schemes. Production CORS entries are separately validated as exact HTTPS origins without credentials, paths, queries or fragments. Unit coverage is in `tests/test_public_origin_validation.py`; the change is awaiting CI.
- The Viewer has only been source-audited. A real browser test must verify Cloud CORS preflight and GET from the separately hosted Viewer origin, ticket redemption, environment/model asset delivery, digest verification, expiry, replay rejection and Gateway revocation.
- The LSL script has only been source-audited. A real SL region test must verify region-corner serialization, explicit region binding, viewer confirmation behavior, retry behavior and the deployed HTTPS endpoint.
- The Viewer currently imports Three.js modules from a pinned public CDN. Before production, decide whether to self-host and pin the viewer runtime assets, and apply the project's supply-chain review policy.
- The current Viewer logs model-load errors and continues rendering other content. Browser acceptance must distinguish optional model failures from a fully successful preview; telemetry must not capture ticket or asset-grant URLs.

No production deployment, live SL test, browser acceptance test, PR merge, or legacy backend deletion is implied by this source audit.
