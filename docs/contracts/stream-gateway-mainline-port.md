# Mobile Web Stream Gateway: clean mainline port notes

Date: 2026-12-25

## Source and target

- Source feature branch: `feat/mobile-web-stream-gateway`
- Source head audited: `76d51c63806fb95d4f0703f115dab47fabed7e82`
- Target clean branch: `feat/stream-gateway-clean-mainline`
- Target base: current `main` (main head at comparison: `291c658e15e60ae222b61c25fb78119a34d79bba`)

The source branch is diverged (25 commits ahead, 12 behind) and its compare includes unrelated scene access, identity hardening, billing, parcel/inventory, and rezzer changes. Do not merge or cherry-pick the source branch wholesale.

## Stream-specific code to port

- `backend/app/routers/streams.py`
- `backend/app/services/stream_signaling.py`
- `backend/app/services/stream_lifecycle.py`
- stream session/ticket/credential models and schemas, but merge only the fields/types needed for stream gateway
- stream config variables and production validation
- FastAPI startup/shutdown sweeper integration
- stream gateway tests and stream-only CI workflow
- stream API contract docs

## Migration collision / dependency finding

Source stream migrations currently form:
- `0011_stream_sessions` -> `0010_inrealm_parcel_access`
- `0012_stream_control` -> `0011_stream_sessions`
- `0013_viewer_sessions` -> `0012_stream_control`

But the current mainline already uses revision `0012_scene_allowed_avatars` with down_revision `0010_inrealm_parcel_access`. This makes the stream migration IDs and chain unsafe to transplant unchanged: two branches would share a revision number and produce multiple heads. The source `0013_viewer_sessions` also drops `inrealm_sl_request_nonces`, which is an unrelated authentication/security migration and must not be bundled into the stream feature without a separate reviewed decision.

## Clean-mainline migration plan

1. Keep the current mainline migration intact.
2. Add stream migrations with unique IDs after the current mainline head, e.g. `0013_stream_sessions_mainline` and `0014_stream_control_mainline` (confirm the actual latest Alembic head before finalizing names).
3. Port stream models without importing the feature branch's unrelated viewer-session authentication changes.
4. Run `alembic heads`, `alembic history`, upgrade-from-current-main tests, and full backend pytest in CI.
5. Verify expiry sweeper and Redis multi-instance signaling under PostgreSQL/Redis before calling this ready.

## Port status (updated 2026-12-25)

The stream-specific implementation has now been ported onto the clean mainline branch without merging or cherry-picking the diverged source branch:

- Added `StreamSession`, `StreamViewTicket`, and `StreamViewCredential` ORM models.
- Added `0013_stream_sessions_mainline`, chained from the current `0012_scene_allowed_avatars` head. The migration does not include the unrelated viewer-session/nonce changes.
- Added stream REST and WebSocket routes, Redis signaling service, expiry sweeper, runtime settings, schemas, OpenAPI auth documentation, CORS header, and application lifecycle hooks.
- Added unit coverage for atomic Redis watcher admission and for multiple independent sessions owned by the same owner.
- Added a dedicated GitHub Actions workflow and opened Draft PR #3.

A safety review found that the source Redis watcher admission path fell back to non-atomic Redis commands after Lua failure. The clean port now fails closed instead, preventing concurrent workers from exceeding the configured watcher limit.

Validation:
- Initial CI run #1 completed successfully for the Redis admission tests before the persistence test and final OpenAPI/CORS corrections were added.
- A fresh PR validation run is queued for the current head and must pass before this port is considered backend-validated.
- Alembic upgrade from the current mainline database, full API tests, Redis multi-instance behavior, PostgreSQL execution, and mobile/Viewer end-to-end playback remain unverified.
- The PR remains Draft; no merge or deployment has been performed.
