# InRealm2 Shared Data Contract (v1)

Status: proposed implementation contract for the initial non-enterable Scene product.

This document is the shared boundary for Backend API, Scene Pack, Web Scene Viewer, SL Gateway, and Security/Tests. Changes affecting this contract require review before implementation branches diverge.

## 1. Product boundary

A Scene is a read-only, viewable composition. It may contain a 360-degree environment image and/or static 3D content. It is not an enterable virtual world.

V1 does not define avatars, locomotion, collision, physics, multiplayer simulation, SL asset transfer, or an in-Viewer rendering bridge.

## 2. Scene Pack

A Scene Pack is a portable ZIP archive with this layout:

    <pack-name>.inrealm
    ├── manifest.json
    ├── assets/
    │   ├── environment/
    │   ├── models/
    │   └── textures/
    └── thumbnails/
        └── preview.jpg

The .inrealm extension identifies a ZIP container. Importers must also accept a ZIP file with the same internal layout. Manifest paths are relative to the pack root.

### 2.1 Manifest v1

Required top-level fields:

| Field | Type | Meaning |
|---|---|---|
| format | string | Must be inrealm-scene-pack |
| formatVersion | integer | Must be 1 |
| scene | object | Scene identity and presentation |
| content | object | Environment and static scene content |

Example manifest:

    {
      "format": "inrealm-scene-pack",
      "formatVersion": 1,
      "scene": {
        "id": "scene_01JEXAMPLE",
        "title": "Ocean Retreat",
        "description": "A quiet ocean environment",
        "createdAt": "2026-12-09T00:00:00Z",
        "updatedAt": "2026-12-09T00:00:00Z"
      },
      "content": {
        "environment": {
          "type": "equirectangular",
          "image": "assets/environment/ocean.jpg",
          "rotationDegrees": 0,
          "exposure": 1
        },
        "models": [{
          "id": "model_001",
          "name": "Lounge Chair",
          "asset": "assets/models/lounge-chair.glb",
          "position": [0, 0, 0],
          "rotation": [0, 0, 0, 1],
          "scale": [1, 1, 1]
        }],
        "thumbnail": "thumbnails/preview.jpg"
      }
    }

### 2.2 Coordinate and asset rules

- 3D model assets in v1 are glTF 2.0 binary (.glb) or JSON (.gltf) files stored under `assets/models/`.
- A `.gltf` file must embed buffer/image resources as data URIs. External network URLs and sidecar file references are not allowed in v1; use GLB or embedded data URIs so a pack remains self-contained and the preview cannot fetch arbitrary external resources.
- Scene coordinates use glTF's right-handed, Y-up convention; distances are meters.
- Position is [x, y, z]; rotation is quaternion [x, y, z, w]; scale is [x, y, z].
- Environment images are stored under `assets/environment/` and use a 2:1 equirectangular projection. Thumbnails are stored under `thumbnails/`. Unsupported projections must be rejected or reported, not silently reinterpreted.
- Asset references must be normalized relative paths. Absolute paths, URL schemes, parent traversal (..), and paths escaping the pack root are invalid.
- Importers must validate file type, declared size, actual size, and archive expansion limits. Do not trust extensions or manifest values.
- V1 is display-only. Imported scripts, executable content, animation logic, and external runtime code are not executed.

### 2.3 Pack identity and versioning

- formatVersion describes the pack format, not the user's editable Scene revision.
- scene.id is a stable logical identifier when a Scene is saved or exported again.
- Save As creates a new Scene ID and retains sourceSceneId provenance when available.
- Import must not silently overwrite an existing Scene. The user chooses create-new or replace, subject to ownership and authorization checks.
- Exported packs must be self-contained; private storage URLs, gateway credentials, visitor tickets, and account secrets must never be embedded.

## 3. Backend resource model

The backend owns persistent records. The pack manifest is portable content, not an authorization document.

- Scene: id, ownerId, title, description, visibility, status, revision, createdAt, updatedAt.
- SceneRevision: immutable revision identifier, Scene ID, manifest, asset references/checksums, creation time.
- ScenePack: pack ID, Scene/revision reference, format version, archive checksum, size, publication state.
- RegionBinding: gateway ID, region identity, Scene ID, enabled state.
- GatewayCredential: credential hash, gateway ID, created/rotated/revoked timestamps. Never store or return the raw credential after creation.
- PreviewTicket: hashed ticket, Scene revision, visitor SL UUID, gateway/region scope, expiry, redemption state.

V1 visibility values: private, unlisted, public. Enforce visibility server-side. An SL UUID alone never proves ownership of an InRealm account.

## 4. API boundary

All endpoints use HTTPS and JSON unless explicitly documented as archive upload/download.

### 4.1 Scene authoring and management

- POST /api/v1/scenes — create an empty Scene.
- GET /api/v1/scenes — list Scenes available to the authenticated owner.
- GET /api/v1/scenes/{sceneId} — read Scene metadata and current revision.
- PATCH /api/v1/scenes/{sceneId} — update editable metadata/settings.
- POST /api/v1/scenes/{sceneId}/revisions — save a new immutable revision.
- POST /api/v1/scenes/{sceneId}/duplicate — Save As; creates a new Scene ID.
- POST /api/v1/scenes/{sceneId}/packs — export/create a Scene Pack.
- POST /api/v1/packs/import — validate and import a Scene Pack.
- GET /api/v1/packs/{packId}/download — authorized pack download.

The backend may select the exact multipart/upload transport, but it must preserve validation and authorization requirements in this contract.

### 4.2 SL presence handoff

The existing endpoint remains POST /api/v1/sl/region-presence.

Required request fields: region_name, region_corner, gateway_owner_id, avatar_id. Authentication is the per-gateway X-InRealm-Gateway credential.

Success response:

    {
      "avatar_id": "00000000-0000-0000-0000-000000000000",
      "url": "https://inrealm.example/preview/TICKET"
    }

The URL resolves to a read-only Scene preview. Its ticket is single-purpose, visitor-scoped, region/gateway-scoped, short-lived, and rate-limited. It grants no Scene editing or pack download rights.

llLoadURL only asks the SL Viewer to open the URL; it does not guarantee or silently force navigation.

### 4.3 Public preview

- GET /preview/{ticket} — validate the ticket and serve the read-only preview bootstrap.
- The preview bootstrap may request only the Scene revision and assets authorized by that ticket.
- Do not put reusable storage credentials or raw private object-store URLs into the page.
- Ticket validation must occur server-side. A ticket cannot be interchangeable between visitors, Scenes, regions, or purposes.

## 5. Common error envelope

Use a stable JSON error shape:

    {
      "error": {
        "code": "invalid_request",
        "message": "The request could not be processed",
        "requestId": "req_..."
      }
    }

Do not expose stack traces, secrets, internal storage keys, or authorization decision details.

Expected status classes: 400 invalid input, 401 unauthenticated/invalid gateway credential, 403 authenticated but not authorized, 404 missing or intentionally undisclosed resource, 409 revision/state conflict, 413 upload too large, 422 invalid pack/content, 429 rate limit, 5xx temporary server failure.

## 6. Cross-workstream acceptance requirements

- Backend API: enforce owner authorization, immutable revisions, gateway credential rotation/revocation, scoped preview tickets, and rate limits.
- Scene Pack: import/export the v1 layout, validate all paths and assets, preserve stable Scene identity, and implement Save As with a new ID.
- Web Scene Viewer: render the environment and static glTF assets in read-only mode; provide orbit/pan/zoom; never enable locomotion or execute pack scripts.
- SL Gateway: send only the documented presence fields; handle request failures and duplicate prompts; never contain a shared platform secret.
- Security/Tests: test path traversal, archive bombs/size limits, malformed manifests, unauthorized Scene access, ticket expiry/scope/replay, revoked gateways, and rate limits.

## 7. Compatibility policy

- Additive optional fields may be introduced without changing formatVersion when old clients can safely ignore them.
- Removing/renaming fields, changing coordinate semantics, changing required fields, or changing ticket authorization semantics requires a new contract version and migration notes.
- Each workstream must pin the contract version it implements and add compatibility tests before merging.
