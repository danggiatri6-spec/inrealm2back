# Durable upload intents and safe blob collection

Status: **partially implemented; automated collection is not implemented and deletion remains disabled**. The Cloud branch now has the `blob_upload_intents` model/migration, compare-and-swap state transitions, a dedicated PostgreSQL digest advisory-lock helper, and upload/revision/Scene-duplication integration. Uploads persist `pending` before storage I/O; after the object write, Asset/quota rows and the `stored` transition commit together, followed by a separate `committed` transition. A crash can leave `pending`, `stored`, or `failed` intents for diagnosis. The read-only orphan audit and manual recovery runbook remain the only supported recovery controls until the collector is implemented and verified.

This document specifies the minimum safe design before adding an automated collector. It deliberately does not authorize deletion of any existing object.

## Invariants

1. A blob is live if it is referenced by either `assets.sha256` or `revision_assets.sha256`. Both tables must be checked; historical revision references are immutable and remain live even when the current Scene asset mapping changes.
2. An active upload intent is a temporary live reference. A collector must not delete a digest while any non-expired intent for that digest exists.
3. Every operation that can create a new reference to a digest and every operation that can delete its object must participate in the same digest-scoped coordination primitive.
4. The object key is derived from a validated SHA-256 digest. The collector must verify the key layout and, where practical, verify object bytes/hash before deletion.
5. Upload failures must never perform best-effort object deletion. A digest may be shared by multiple Owners and Scenes.
6. The collector is disabled by default. It must be explicitly enabled only after migrations, concurrency tests, and operational safeguards are deployed.

## Upload-intent state machine

Proposed durable table: `blob_upload_intents`.

Minimum fields:

- `id`: opaque primary key.
- `sha256`: validated 64-character lowercase digest, indexed.
- `owner_id`, `scene_id`, `asset_path`: upload scope.
- `size_bytes`, `media_type`: validated metadata.
- `state`: `pending`, `stored`, `committed`, or `failed`.
- `created_at`, `updated_at`, `expires_at`.
- Optional `failure_code` for operational diagnosis; never store raw credentials or uploaded content.

Allowed transitions:

- `pending -> stored`: object write completed; in the same DB transaction the Asset row, owner quota ledger, and `stored` intent state are committed atomically.
- `stored -> committed`: a separate finalization marker after the Asset/quota transaction is already durable. A crash before this marker leaves a `stored` intent with a live Asset reference; the collector must recheck references and must not treat the state alone as permission to delete.
- `pending|stored -> failed`: explicit terminal failure after the request has stopped; retain the row for a bounded diagnostic period.
- A retry may create a new intent for the same digest. Do not revive an expired intent without re-establishing the digest lock.

**Current retention decision:** no upload-intent state is automatically pruned. `expires_at` is an eligibility/lease boundary for `pending` and `stored` work, not a row-retention deadline. In particular, `failed` and `committed` rows remain audit evidence for orphan investigation. Do not add intent deletion to the preview-ticket/asset-grant cleanup job. A future retention policy must first provide a durable, independently queryable audit/manifest record for every removed intent, prove that cursor-based orphan review remains complete after pruning, and include lock-aware concurrency and restore tests. Until then, intent-table growth is accepted as the safer trade-off and must be monitored.

## Required upload protocol

1. Validate request size, media type, logical asset path, and calculate SHA-256 before any object-store write.
2. Acquire a **dedicated PostgreSQL connection** from the shared SQLAlchemy Engine, separate from the request's ORM `Session`. Put that connection in `AUTOCOMMIT` isolation before acquiring the session-level advisory lock (for example, `engine.connect().execution_options(isolation_level="AUTOCOMMIT")`). Use a stable 64-bit key derived from the full digest (for example, PostgreSQL `hashtextextended(digest, 0)`).
3. Keep that exact dedicated connection checked out until the operation finishes. Do not acquire the lock on the request Session's connection: `Session.commit()` may return its connection to the pool while a session-level lock survives, leaking the lock into another request. Always issue `pg_advisory_unlock` on the same dedicated connection in `finally`, before closing/returning it to the pool. PostgreSQL releases the session lock if the connection is lost or the process crashes.
4. With the digest lock held, create and commit a `pending` intent using a separate durable ORM transaction. If this fails, do not write the object.
5. In the request DB transaction, perform owner quota registration and Asset insertion; write the content-addressed object while the digest lock remains held.
6. Transition `pending -> stored` and commit it atomically with the Asset and owner quota rows. Then transition `stored -> committed` in a second transaction. If the process crashes between these commits, the `stored` intent and live Asset reference remain visible; the collector must always recheck both reference tables.
7. Release the advisory lock in a `finally` block, then return the response. If the process crashes, PostgreSQL releases the session lock automatically; the durable intent remains for recovery.

Set a bounded statement timeout on the dedicated lock connection and return a retryable service error rather than allowing unbounded request queues. For operations that need multiple digest locks (such as publishing a revision containing several assets), acquire unique digests in sorted order and release them in reverse order to avoid deadlocks. Every reference-creating path must participate: upload (`assets`), revision creation (`revision_assets`), and Scene duplication (both copied Asset rows and revision snapshots). Review any future import/restore path against the same rule.

## Required collector protocol

For each candidate digest:

1. Acquire the exact same dedicated PostgreSQL digest lock used by uploaders.
2. Re-read the intent rows and both reference tables **after acquiring the lock**.
3. Skip the digest if any `assets.sha256` reference exists, any `revision_assets.sha256` reference exists, or any unexpired `pending|stored` intent exists.
4. Require the candidate intent to be terminal/expired and older than a configurable grace period. The grace period must exceed the maximum request duration and account for operational recovery windows.
5. Re-check storage key layout, object size, and digest metadata. Record the candidate and decision before deletion.
6. Delete only the exact content-addressed key while still holding the digest lock. Make deletion idempotent; record success/failure and preserve an audit trail.
7. Release the lock. A crash after deletion but before recording completion must be safe to retry.

The collector must not rely on a prior orphan-audit report as authorization. It must re-check live references while holding the shared lock immediately before deletion.

## Concurrency and crash tests required before enablement

- Two simultaneous uploads of the same digest by the same Owner.
- Two simultaneous uploads of the same digest by different Owners.
- Upload racing with collection: collector waits or skips; it must never delete an object that the upload subsequently references.
- Collector racing with a revision publish that creates a `revision_assets` reference.
- Crash after intent commit but before object write.
- Crash after object write but before marking `stored`.
- DB failure after object write but before Asset/quota commit.
- Crash after Asset/quota commit but before response delivery.
- Collector crash after object deletion but before audit completion.
- Advisory-lock timeout and database connection loss release behavior.
- SQLite/unit-test behavior must not be mistaken for PostgreSQL lock correctness; lock-race tests must run against PostgreSQL in CI.

## Rollout and operational controls

- Ship schema and upload protocol before shipping any deletion code.
- Implement the lock helper using a dedicated Engine connection in AUTOCOMMIT mode; do not hold a session advisory lock on a request ORM Session connection across `commit()`.
- The current intent-backed report command is read-only and bounded (default 100 digests, maximum 1000). It verifies the downloaded bytes against the content-addressed SHA-256 before reporting a candidate. Use its exclusive `--after-digest` cursor and `next_after_digest` output to continue through the digest keyspace; a single first-page scan is not a complete inventory. Compare its decisions against the existing whole-storage read-only orphan audit. This report is not authorization to delete objects.
- Require an explicit feature flag, dry-run default, bounded batch size, metrics, structured audit logs, and alerting.
- Keep automated deletion disabled until PostgreSQL race tests and a staging recovery drill pass.
- Never configure object-store lifecycle expiration on the content-addressed prefix.
- Keep the existing manual recovery runbook as the fallback. If writes cannot be paused and the automated lock-aware collector is not deployed, do not manually delete candidates.

## Current implementation status

Implemented on the migration branch: upload-intent schema/state helper; dedicated AUTOCOMMIT Engine connection for session-level PostgreSQL advisory locks with bounded lock wait; lock held across upload commits and object-store I/O; deterministic sorted multi-digest locking; upload, revision publish, and Scene duplication reference creation use the same lock protocol. SQLite deliberately does not provide distributed locking and is not evidence of production lock safety. PostgreSQL lock concurrency tests are included in CI. A lock-aware, bounded, read-only intent-backed orphan review is now implemented (`backend/app/services/blob_collector.py`, `scripts/report_intent_backed_orphans.py`). It rechecks both reference tables and active/recent intents while holding the shared digest lock, re-reads object bytes and independently verifies SHA-256, supports exclusive digest-cursor pagination to avoid repeatedly scanning only the first lexical page, and reports candidates without deleting anything. `tests/test_upload_crash_windows.py` now exercises the three durable crash windows through the real upload endpoint: abrupt exit after the `pending` commit but before object write; abrupt exit after object write but before the Asset/quota/`stored` commit; and abrupt exit after Asset/quota plus `stored` commit but before finalization. It also covers an object-store exception and an ambiguous database commit acknowledgement (the DB commit succeeds but the application loses the acknowledgement). Assertions inspect the persisted intent state, Asset rows, owner blob ledger, quota counter, and simulated object bytes. These are deterministic in-process fault-injection tests using a `BaseException` to bypass request exception handlers; they are not substitutes for an OS-level process kill, network partition, or real provider failure drill. Not implemented: destructive collector, hard process-kill/provider-failure drills, intent retention/pruning policy (intents are deliberately not pruned), and production/staging recovery drill. No automatic object deletion is enabled.


## Stale upload-intent audit (report-only)

Run `python scripts/audit_stale_upload_intents.py --stale-hours 24 --limit 100`
to inspect old intent rows. The report is bounded and resumable with
`--after-id`; it takes the same per-digest lock used by writers before
rechecking current Asset and immutable RevisionAsset references and verifying
the stored object's SHA-256.

The report distinguishes stale `pending`/`stored` intents requiring
reconciliation, referenced objects that must not be collected, failed intents
with verified unreferenced objects, committed intents without a current
reference, missing objects, and integrity/storage errors. These are diagnostic
assessments only: the command does not change intent states, create references,
or delete objects. Tests explicitly cover immutable `revision_assets` references even without a current `assets` row, missing objects, and hash-mismatched objects. Missing or corrupt bytes remain review cases and are never classified as safe deletion candidates. A `committed` intent without a current Asset/RevisionAsset
reference is not automatically proof of an orphan; it remains a manual-review
case because historical evidence and concurrent lifecycle operations matter.
