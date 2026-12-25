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

The shared `dev-owner-key-change-me` key is a development-only compatibility shortcut. It is rejected in production. New local owner credentials can be issued by setting `INREALM_PROVISIONING_KEY` and calling the provisioning endpoint.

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
- `INREALM_VIEWER_SESSION_TTL`: default viewer session lifetime in seconds (300–7776000; default 30 days). Viewer identity no longer uses a shared HMAC secret.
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

The native Viewer no longer embeds a shared HMAC secret and no longer sends
avatar UUID / username / signature / nonce headers. Instead:

1. A trusted server-side caller (provisioning key) mints a viewer session bound to
   an attested SL avatar: `POST /api/v1/admin/viewer-sessions`
   `{"avatar_uuid": "...", "username": "...", "label": "...", "attestation_ref": "..."}`
   → `session_token` (shown once; only its SHA-256 hash is stored), with bounded
   TTL (`INREALM_VIEWER_SESSION_TTL`, 300 s – 90 days) and explicit revocation
   (`POST /api/v1/admin/viewer-sessions/{session_id}/revoke`).
2. The Viewer stores the per-user token in `InRealmViewerSessionToken` and sends
   it as `Authorization: Bearer <token>` (or `X-InRealm-Viewer-Session`). Before
   using it for SL features it calls `GET /api/v1/viewer/session` and refuses to
   send the token when the session's bound avatar UUID differs from the SL avatar
   currently logged in. `POST /api/v1/viewer/session/sign-out` revokes it.
3. The backend derives avatar UUID and username exclusively from the session row
   (`require_sl_avatar`). Any `X-InRealm-SL-*` headers are ignored; missing,
   unknown, revoked or expired tokens get 401. Without a valid provisioned
   session the inventory / purchase / parcel endpoints are closed.

Checkout services sign `guest-orders` and `guest-purchase` entitlements with
`INREALM_CHECKOUT_SECRET`; this secret must never be shipped to browser code.

Important security boundary: provisioning attestation replaces the extractable
shared secret, but there is still no authoritative Linden Lab identity API in
this backend. Only an operator / future in-world SL-login verifier holding the
provisioning key may mint sessions; until such verification is integrated, do
not hand-mint sessions for arbitrary UUIDs. Parcel-instance mutations require an
enabled owner-managed ACL; missing ACLs deny rez/copy/transform/delete by
default. The ACL is an application-level grant registry, not a live Linden Lab
land-rights check. Do not treat the Viewer UI as an authorization boundary.
