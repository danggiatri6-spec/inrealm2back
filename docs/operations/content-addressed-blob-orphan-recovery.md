# Content-addressed blob orphan recovery

## Scope

This runbook covers objects left in private object storage when an upload writes a
content-addressed blob successfully but the surrounding database transaction does
not commit. The upload flow currently registers the logical Asset and owner quota
inside a database transaction, writes the blob, and commits the transaction last.
A failed commit can therefore leave an object with no committed Asset row.

The same SHA-256 object can be referenced by multiple Scenes and multiple Owners.
An upload exception is not proof that the object is unreferenced.

## Safety rules

- Never delete a blob from an upload request's exception handler.
- Never infer that a blob is unused from the absence of one Scene/path reference.
- Treat both `assets.sha256` and immutable `revision_assets.sha256` as live
  references. Check across every owner and every Scene.
- Keep the orphan audit read-only. Its report is a candidate list, not deletion
  authorization.
- Do not enable bucket lifecycle expiration on the content-addressed prefix.
- Preserve object versioning/backup policy independently of application cleanup.


## Referenced object integrity audit

The orphan scan answers whether a digest has database references; it does not
prove that referenced object bytes still exist or match their content address.
Use the separate read-only integrity audit for that question:

```bash
python scripts/audit_asset_integrity.py --offset 0 --limit 1000
```

The command reads the union of all `assets.sha256` and immutable
`revision_assets.sha256` values across every Owner and Scene. For each selected
digest it calls the configured storage reader, checks the returned bytes against
the SHA-256 digest, and classifies the result as:

- `verified`: object bytes were read and match the digest;
- `missing`: the storage backend positively reported that the object is absent;
- `corrupt`: the digest is malformed, the storage reader reports an integrity/
  size validation failure, or returned bytes do not match the digest;
- `unavailable`: the storage provider could not complete the read, so no
  integrity conclusion can be made.

The audit is bounded by `--limit` (1-10000) and supports `--offset` for
subsequent pages. Continue while `has_more` is true. A provider permission,
network, or service error is reported as unavailable, never as missing. The
report intentionally includes digests and classifications rather than object
URLs, credentials, or provider error strings.

This check downloads each selected referenced object through the normal
integrity-checking storage reader. Schedule it with appropriate bandwidth and
cost controls. It is read-only: it does not repair, overwrite, delete, or change
database records. A verified digest does not certify the logical Manifest or
asset metadata; use the Scene asset inventory for that separate comparison.

## Current safe operating procedure

1. Run `python scripts/audit_orphan_blobs.py` against the production database and
   the configured private object store. Save the timestamped JSON report.
2. Wait through an operational grace period of at least 7 days. Re-run the audit
   and compare candidates. A blob must remain unreferenced in both reports.
3. For each candidate, verify its SHA-256 key and object metadata/size. Confirm
   there is no active upload or deployment migration in progress.
4. Before deletion, pause asset uploads (or otherwise establish a maintenance
   window that prevents a concurrent upload from creating a reference to the
   same digest). Re-run the read-only audit while writes are paused.
5. Delete only individually reviewed candidate keys using the storage provider's
   administrative tooling. Do not bulk-delete by prefix. Record the digest, size,
   bucket/key, audit timestamps, operator, and deletion result.
6. Resume uploads and retain the audit reports and deletion log with the backup
   records.

If uploads cannot be paused, do not delete candidates. Escalate for a future
digest-level coordination mechanism that serializes object creation/reference
registration with garbage collection.

## Why the maintenance window matters

A read-only reference scan alone is subject to a race: after the scan observes no
database reference, a concurrent upload can register the digest and rely on the
already-existing object. Deleting that object after the scan would break the new
reference. The current implementation does not yet provide a database-backed
digest lock shared by upload writers and a garbage collector, nor a durable upload
intent state machine. Therefore automated deletion is intentionally unsupported.

## Future implementation requirements

A production-grade collector must not be implemented as a simple
`list objects → query references → delete` loop. It needs all of the following:

- A durable upload-intent record committed before writing the object, with explicit
  pending, stored, committed, and failed/retryable states and timestamps.
- A digest-scoped coordination primitive used by every upload/reference writer
  and the collector. PostgreSQL advisory locks or a dedicated digest-lock row
  are candidates; lock lifetime and transaction boundaries must be specified.
- A collector that obtains the same digest lock, checks all Asset and
  RevisionAsset references plus non-expired upload intents, and only then marks
  a candidate eligible for deletion.
- A grace period and idempotent recovery for process crashes at every state
  transition.
- Tests for concurrent same-digest uploads from different owners, collector vs
  upload races, object-store success followed by DB failure, retry after process
  crash, and immutable revision references.
- Provider-specific deletion/versioning behavior and audit logging.

Until those conditions and concurrency tests exist, the read-only audit plus
manual maintenance-window procedure is the supported recovery path.


## Owner-scoped referenced blob integrity audit

For a single Scene, the Owner Console invokes the authenticated Cloud endpoint `POST /api/v1/scenes/{scene_id}/assets/integrity-audit` in pages of at most 50 distinct digests. This is separate from the global operations CLI audit: the API query is scoped to the authenticated Owner's Scene and reports the paths and revision numbers for each digest. It reads and hashes object bytes, is rate-limited per Owner+Scene, and performs no writes or deletion. If storage cannot be reached, the result is `unavailable`; operators must not treat that as proof of absence. The API does not repair assets.


## Immutable referenced-object repair

A missing or corrupt object may be restored only from bytes that reproduce an existing immutable `RevisionAsset` reference exactly. Use the Owner-authenticated Scene repair endpoint from the Owner Console, supplying the Scene ID, historical asset path, revision number, expected SHA-256 and replacement file. Cloud verifies Owner/Scene scope, the exact historical tuple, recorded byte size and recomputed SHA-256 before writing under the shared digest lock. It then reads back and verifies the object.

The operation does not alter revision history, asset metadata rows or quota accounting. It is not a general-purpose overwrite endpoint: bytes with any different digest or size are rejected before object storage is modified. If the original bytes are unavailable, the historical revision remains unresolved; do not create substitute bytes or rewrite its digest. Re-run the integrity audit after repair. Deletion remains a separate manual-review process and is not exposed by this repair API.

## Production S3-compatible storage acceptance gate

The application configuration selects the bucket and optional endpoint; it does
not prove that the bucket is private, that IAM is least-privilege, or that backup
and versioning controls are enabled. The adapter uses the standard boto3
credential provider chain. Do not put access keys, secret keys, session tokens,
KMS material, bucket credentials, or customer data in the repository, issue
comments, CI logs, or this runbook.

Before any production repair or upload is authorized, an operator and reviewer
must record and verify all of the following in the approved operations system
(not in Git):

1. **Target identity:** cloud account/project, provider, region, bucket name,
   endpoint (if non-AWS), and configured object prefix. Confirm the application
   environment is the intended production environment and that the bucket is
   dedicated/approved for this service. Do not infer these values from code.
2. **Private access:** public access blocks are enabled; bucket policy denies
   anonymous/public reads and insecure transport; objects are not made public
   through ACLs; object ownership and access logging follow the provider's
   recommended private-bucket model.
3. **Encryption:** default encryption at rest is enabled. If a customer-managed
   KMS key is used, verify the workload identity has only the required key
   permissions and that key recovery/rotation procedures are documented.
4. **Workload identity and IAM:** use the hosting platform's workload identity
   or role-based credentials where available, not long-lived static keys.
   Scope permissions to the intended bucket/prefix and required operations
   (GetObject, PutObject, and HeadObject); add only provider-required bucket-level
   or KMS permissions after review. The runtime does not need broad bucket
   administration or object deletion for normal application operation. Confirm
   credential rotation and revocation procedures.
5. **Transport and endpoint:** use the provider's trusted HTTPS endpoint.
   INREALM_S3_ENDPOINT_URL, when configured in production, is required by
   application validation to begin with https://; confirm certificate
   validation is not bypassed by infrastructure configuration.
6. **Recovery controls:** enable and verify object versioning or an equivalent
   recoverable backup mechanism, retention/restore procedures, and audit logs
   for object reads/writes and policy changes. Do not configure automatic
   expiration/deletion on the content-addressed asset prefix.
7. **Controlled live drill:** use an explicitly approved non-customer test Scene
   and immutable revision whose exact original bytes are retained. First verify
   the target identity and backup state. Exercise the Owner-scoped repair path
   only with those exact historical bytes, then run the integrity audit and
   independently verify the object key, byte count and SHA-256 using approved
   provider tooling. Confirm audit events were recorded and restore the test
   Scene's operational state. Never invent replacement bytes or overwrite an
   unrelated digest.
8. **Evidence and sign-off:** record environment, provider, bucket/prefix
   identifier, workload identity (not credentials), policy review, encryption,
   versioning/backup evidence, test Scene/revision, digest, byte count, audit
   result, operator, reviewer and timestamp. Store evidence in the approved
   restricted operations system.

The current automated S3 adapter regression uses an in-memory S3-compatible
double. It is not evidence that any real provider, bucket, IAM policy, KMS key,
network path, versioning configuration, or audit trail works. Until the live
drill and review above are complete, mark production object-store acceptance
**not verified** and do not claim production readiness.

