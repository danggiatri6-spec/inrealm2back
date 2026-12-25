# InRealm2 Cloud

Cloud-side API and backend implementation for InRealm2.

## Status

The backend source has been imported to the `migration/backend-import` branch from `danggiatri6-spec/inrealm2`. This branch is a migration baseline, **not a production-ready deployment**. Review the migration notes before deploying.

## Responsibilities

- FastAPI Cloud API, per-owner/gateway authentication and persistence.
- Scene metadata, immutable revisions and asset storage/delivery.
- Scene Pack validation/import-export library and schema.
- Second Life region-presence gateway API and LSL integration.
- Shared protocol contracts, tests and operational scripts.

The Web Viewer and owner UI remain in the public `inrealm2` repository and are not served by this API.

## Local development

```bash
chmod +x scripts/run_local.sh
./scripts/run_local.sh
```

In another terminal:

```bash
source .venv/bin/activate
PYTHONPATH=$PWD python scripts/seed_demo.py
```

API docs: `http://127.0.0.1:8000/docs`  
Health: `http://127.0.0.1:8000/api/health`

Owner API access uses individually provisioned credentials. Set `INREALM_PROVISIONING_KEY` and call the owner credential provisioning endpoint; there is no shared Viewer-side owner key.

## Cloud / Viewer configuration

- `INREALM_PUBLIC_BASE_URL`: public HTTPS Cloud API origin.
- `INREALM_VIEWER_BASE_URL`: separately hosted Viewer origin.
- `INREALM_CORS_ORIGINS`: comma-separated exact Viewer/browser origins.
- `INREALM_PROVISIONING_KEY`: privileged key used only to issue/revoke owner API credentials; required in production.
- `INREALM_REDIS_URL`: Redis connection URL for distributed rate limiting; required in production.
- `INREALM_DATABASE_URL`: PostgreSQL URL using `postgresql+psycopg://`; required in production.
- `INREALM_STORAGE_BACKEND=s3`: selects private S3-compatible storage; required in production.
- `INREALM_S3_BUCKET`: private asset bucket; required in production.
- `INREALM_S3_REGION`: object-storage region (defaults to `us-east-1`).
- `INREALM_S3_ENDPOINT_URL`: optional custom S3-compatible endpoint.
- `INREALM_ENV=production`: enables production configuration checks.
- `INREALM_DATA_DIR`: persistent data directory.
- `INREALM_VIEWER_SESSION_TTL`: viewer session lifetime in seconds (300–7776000; default 30 days). Viewer identity uses opaque server-issued session tokens; no shared HMAC secret is shipped in the Viewer.
- `INREALM_CHECKOUT_SECRET`: at least 32 characters in production; verifies checkout-signed inventory entitlements.
- `INREALM_ASSET_ALLOWED_HOSTS`: comma-separated HTTPS hostnames allowed for inventory GLB asset URLs; required in production.

### Provision an owner API key

Send `POST /api/v1/admin/owners` with header `X-InRealm-Provisioning-Key` and JSON body:

```json
{"owner_id":"owner-123","label":"Primary account"}
```

The response contains a random `api_key` shown once. Store it securely. The database stores only its SHA-256 hash. Revoke it with `POST /api/v1/admin/owners/{credential_id}/revoke` using the provisioning header.

Never expose the provisioning key to the Viewer or browser. Never commit it to source control. The SL-linked inventory and parcel-instance tables are introduced by Alembic revisions `0009_sl_inventory_instances` and `0010_inrealm_parcel_access`; apply them with `alembic upgrade head` before deploying the application version. Production schema changes must be applied with `alembic upgrade head` before deploying the application version. Production uses PostgreSQL, Redis and private S3-compatible object storage; local SQLite/filesystem storage is for development and tests only.

## Documentation

Start at [docs/README.md](docs/README.md). The [backend developer guide](docs/development/backend-developer-guide.md) describes the route groups, data model, critical transaction flows, security boundaries and test strategy.

See [Cloud Migration and Deployment Boundary](docs/operations/migration-and-deployment.md) for migration scope, deployment boundary, known limitations and deletion acceptance gates.


## SL-linked Inventory and parcel instances

The native Viewer stores a per-avatar opaque session token in `InRealmViewerSessionToken` and sends it as `Authorization: Bearer <token>`. A trusted server-side operator provisions the token with `POST /api/v1/admin/viewer-sessions`; only the SHA-256 token hash is stored. The session is bound to one avatar UUID and username, expires according to `INREALM_VIEWER_SESSION_TTL`, and can be revoked. The Viewer verifies `GET /api/v1/viewer/session` before using the token and refuses to use a token bound to a different logged-in avatar. Checkout services sign `guest-orders` and `guest-purchase` entitlements with `INREALM_CHECKOUT_SECRET`; this secret must never be shipped to browser code.

Important security boundary: viewer-session provisioning must follow an out-of-band trusted avatar-ownership attestation. This backend does not call a Linden Lab identity-verification API; an operator must not mint sessions for arbitrary, unverified UUIDs. Parcel-instance mutations require an enabled owner-managed ACL; missing ACLs deny rez/copy/transform/delete by default. The ACL is an application-level grant registry, not a live Linden Lab land-rights check. Parcel owner and builder UUIDs must be provisioned from a trusted land-permission workflow; never accept Viewer-supplied UUIDs as proof of ownership or group permissions. Do not treat the Viewer UI as an authorization boundary.
