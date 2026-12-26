# Mobile Web Stream Gateway: clean mainline port notes

Date: 2026-12-25

## Source and target

- Source feature branch: `feat/mobile-web-stream-gateway`
- Source head audited: `76d51c63806fb95d4f0703f115dab47fabed7e82`
- Target clean branch: `feat/stream-gateway-clean-mainline`
- Target base: current `main` (main head at comparison: `291c658e15e60ae222b61c25fb78119a34d79bba`)

The source branch is diverged (25 commits ahead, 12 behind) and its compare includes unrelated scene access, identity hardening, billing, parcel/inventory, and rezzer changes. Do not merge or cherry-pick the source branch wholesale.

## Migration collision / dependency finding

The source stream migration chain reused revision IDs that conflict with the current mainline history. The current mainline already uses `0012_scene_allowed_avatars` after `0010_inrealm_parcel_access`. The source `0013_viewer_sessions` also drops `inrealm_sl_request_nonces`, an unrelated authentication/security table.

The clean port therefore keeps the mainline history intact and adds `0013_stream_sessions_mainline` after `0012_scene_allowed_avatars`. It adds only stream session, ticket, and credential tables; it does not include the unrelated viewer-session/nonce changes.

## Port status (updated 2026-12-25)

The stream-specific implementation has been ported onto the clean mainline branch without merging or cherry-picking the diverged source branch:

- Added `StreamSession`, `StreamViewTicket`, and `StreamViewCredential` ORM models.
- Added `0013_stream_sessions_mainline`, chained from `0012_scene_allowed_avatars`.
- Added stream REST and WebSocket routes, Redis signaling service, expiry sweeper, runtime settings, schemas, OpenAPI auth documentation, CORS publisher header, and application lifecycle hooks.
- Added unit coverage for atomic Redis watcher admission, fail-closed behavior when Redis Lua admission fails, multiple independent sessions per owner, and API/OpenAPI/CORS registration.
- Added a dedicated GitHub Actions workflow and opened Draft PR #3.

A safety review found that the source Redis watcher admission path fell back to non-atomic Redis commands after Lua failure. The clean port now fails closed instead, preventing concurrent workers from exceeding the configured watcher limit.

## Validation

Latest validated commit: `e276057ac992ca9caab76ed92208ed95a4aa7b35`.

- GitHub Actions run [#51782445119](https://github.com/danggiatri6-spec/inrealm2back/actions/runs/51782445119): **success**.
- Stream unit test suite: passed.
- Full Alembic chain `alembic upgrade head` against a fresh SQLite database: passed.
- `alembic current` after upgrade: passed; the migration reached the configured head.
- CI now triggers for changes under `backend/**`, `alembic/**`, `alembic.ini`, and the workflow itself.

Still not validated:

- PostgreSQL-specific migration execution against the production database engine.
- Redis multi-instance signaling, expiry/revoke races, and real Redis integration.
- Full backend regression suite outside the stream-focused tests.
- Viewer-side capture/Sidecar implementation, public TURN connectivity, and real mobile WebRTC playback.

The PR remains Draft; no merge or deployment has been performed.
