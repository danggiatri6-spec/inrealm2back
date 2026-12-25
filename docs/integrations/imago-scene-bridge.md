# Imago → InRealm scene bridge

This integration saves a scene from the Imago editor into the InRealm Cloud scene library. It does **not** deploy the scene into Second Life and does not consume a paid deployment slot.

## Request flow

1. The Imago browser calls `POST /api/inrealm/export-token` on the Imago API using the normal HttpOnly Imago session cookie.
2. The Imago API verifies the current effective role and resolves the requested Imago space in PostgreSQL.
   - Creator: the source space must be owned by the authenticated Creator.
   - Admin (including super-admin): the source space may be saved within the admin's management scope.
3. Imago signs a 90-second HMAC token scoped to exactly one source scene and the `scene:write` operation.
4. The browser uploads a self-contained GLB plus the complete source `sceneManifest` to
   `POST /api/v1/integrations/imago/scenes` on `viewer.inrealm.cc`.
5. InRealm verifies the shared signature, expiry, audience, role, scene scope, and single-use `jti`; it stores the GLB as a Scene Pack v2 object and preserves the complete Imago manifest in the revision's `imago.sourceManifest` field.

The browser never receives either service's shared HMAC secret or a long-lived InRealm Owner API key.

## Environment

Generate one strong secret (at least 32 characters), then set the **same exact value** in both services:

- Imago API: `IMAGO_INREALM_BRIDGE_SECRET`
- InRealm Cloud API: `INREALM_BRIDGE_SECRET`

Add `https://inrealm.cc` to InRealm's `INREALM_CORS_ORIGINS`. The Imago API's `IMAGO_ALLOWED_ORIGIN` must include the deployed Imago web origin. The Imago web build uses `VITE_INREALM_VIEWER_API_BASE_URL=https://viewer.inrealm.cc`.

Do not put either secret in a `VITE_*` variable or browser configuration.

## API contract

### Imago token issuance

`POST /api/inrealm/export-token`

Request:

```json
{ "sourceSceneId": "<Imago space UUID or slug>" }
```

Response includes a short-lived `token`, `tokenType: "Bearer"`, role, and the resolved source owner. Creator ownership is checked server-side before a token is issued.

### InRealm scene list

`POST /api/inrealm/scene-list-token` on the Imago API issues a one-use `scene:read` token. Creators can list their own imported scenes; Admins (including super-admin) can list all Imago-owned scenes. The InRealm Owner Console uses that token with `GET /api/v1/integrations/imago/scenes`.

### InRealm scene save

`POST /api/v1/integrations/imago/scenes` (multipart form)

- `metadata_json`: `sourceSceneId`, `sourceRevision`, `title`, `description`, `visibility`, and `sceneManifest`.
- `file`: self-contained GLB, uploaded as `objects/scene.glb`.
- Authorization: one-use Imago Bearer token.

The save is idempotent by Imago owner + source scene ID: the first save creates an InRealm Scene; later saves create a new immutable revision on that same Scene. Each save leaves the InRealm Scene in `draft` status. Publishing and deployment are separate actions.

## Scene compatibility

The exported GLB contains supported visible mesh geometry and embedded textures. Imago's complete source manifest is preserved in the Scene Pack v2 `imago` extension, including sky, water, and primitive definitions. The current native Viewer GLB layer does not yet render every Imago-only environment or interaction field. Those fields are retained rather than silently discarded, but must not be described as fully rendered until the Viewer runtime consumes them.

## Deployment boundary

Saving a scene does not create a Second Life deployment. Deployment remains a separate Avatar-owned operation. It must use paid deployment slots, allow multiple simultaneous scenes when multiple slots are paid, and must not require Parcel ownership or Parcel ACLs. This bridge intentionally does not create or move deployments.
