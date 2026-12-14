# Scene Asset and Panorama Delivery Contract v1

Status: shared implementation contract for backend, web and native Viewer workstreams.

## 1. Immutable identity

Every published Scene revision is immutable. Each referenced asset is identified by:
- `scene_id`
- `revision_number`
- normalized relative `asset_path`
- `sha256`
- `size_bytes`
- media type (validated from allowlisted file type/content)

A later upload to the same logical path creates a new asset digest and may be used only by a later Scene revision. Existing revision-to-digest mappings never change.

## 2. Asset intake

- Only authenticated Scene owners may upload or replace assets.
- Accept bounded request bodies (initial development limit: 64 MiB per asset).
- Accept only normalized relative paths matching the Scene Pack v1 path policy.
- Never accept arbitrary remote URLs; never fetch a publisher-supplied URL server-side.
- Store bytes in a private content-addressed store. Public static hosting is not the authority for private Scene assets.
- A revision save must verify that every manifest-referenced asset exists and snapshot its digest into revision asset records.

## 3. Parcel binding and descriptor

The authenticated Viewer independently reads its current SL parcel identity and resolves the exact tuple:
`grid_id + region_id + region_handle + parcel_id`.

A descriptor is valid only when:
- binding is active and revision-current;
- Scene is published and visible to the authenticated user;
- referenced immutable Scene revision exists;
- that revision references an uploaded panorama asset;
- the panorama digest is pinned.

The LSL gateway may report presence only. It is never an authorization source.

## 4. Short-lived delivery grant

- Grant scope: one authenticated user, one Scene, one immutable revision, one exact relative asset path and SHA-256, read-only.
- Initial maximum lifetime: 300 seconds.
- Token is opaque and stored hashed server-side; possession authorizes only the exact asset scope.
- Recheck authorization before issuing the grant. Delivery verifies expiry, scope, revision and digest.
- Response may contain a same-origin relative delivery endpoint and grant token; it must never expose private filesystem paths, bucket credentials, storage origin secrets or publisher-controlled URLs.
- No URL-fetch proxy and no arbitrary path access.

## 5. Viewer behavior

- The Viewer fetches the descriptor and asset using the configured InRealm2 API/trusted delivery origin.
- It verifies expected digest before activating the panorama.
- It performs texture upload/binding on the render thread.
- Failure or grant expiry restores normal SL sky/rendering; no SL Avatar or simulator state changes.

## 6. Web behavior

- Owner UI uploads/imports through authenticated API routes and displays revision/digest metadata.
- Owner UI may create and manage parcel bindings.
- It must not display private storage paths or persist bearer credentials in localStorage.
- Read-only visitor preview remains separate from owner management.

## 7. API shape (v1 target)

- `PUT /api/v1/scenes/{sceneId}/assets/{assetPath}` — raw asset bytes; owner-only.
- `POST /api/v1/scenes/{sceneId}/revisions` — validates manifest and snapshots referenced asset digests.
- `GET /api/v1/sl/parcels/panorama/resolve` — authenticated exact parcel lookup.
- Resolve response includes Scene/revision identity, panorama path/digest, binding revision, rotation/exposure and a short-lived scoped grant.
- `GET /api/v1/delivery/assets/{grant}` — serves only the exact asset pinned by that grant.

This contract intentionally does not define avatar sessions, Avatar replication, locomotion, collision, or SL cache transfer.


## 8. Owner-scoped blob integrity audit

`POST /api/v1/scenes/{scene_id}/assets/integrity-audit` accepts an offset and a limit (1–50) and verifies the actual bytes for a bounded page of distinct digests referenced by that owned Scene's Asset and immutable RevisionAsset rows. The response groups each digest with its paths and referencing revisions and classifies it as `verified`, `missing`, `corrupt` or `unavailable`.

The endpoint requires Owner authentication, returns 404 for a Scene outside the Owner's scope, and applies a per-owner/per-Scene rate limit. It reads object bytes but does not write database records or object storage. The response explicitly reports `read_only: true` and `deletion_performed: false`. A digest appearing in several paths or revisions is checked once per page. Operators should page through large inventories and treat `unavailable` as inconclusive, not as missing. No automatic repair or deletion is performed.
