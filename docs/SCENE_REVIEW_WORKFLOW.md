# InRealm scene review workflow

Scene editing permission and publication approval are separate capabilities.

## Lifecycle

1. A newly created scene starts as `draft`.
2. The scene owner uploads assets and creates the first revision. The backend automatically sets the scene to `pending_review`.
3. The owner may explicitly confirm submission with `POST /api/v1/scenes/{scene_id}/submit-review`; this never publishes the scene.
4. An InRealm administrator reviews the pending queue.
5. Only the provisioning-admin credential can approve a scene. Approval changes `pending_review` to `published`.
6. Preview, catalog visibility, and deployment continue to require `published`.

Owners cannot set `Scene.status` through `PATCH /api/v1/scenes/{scene_id}`. Status is not part of `SceneUpdate`.

## Admin endpoints

- `GET /api/v1/scenes/admin/pending-review`
- `POST /api/v1/scenes/admin/{scene_id}/approve`

Both require the `X-InRealm-Provisioning-Key` header. Keep this credential server-side; never ship it in a browser bundle or Viewer settings.

## Revision safety

Creating a new revision, restoring an older revision, repairing revision assets, or uploading terrain/water to a published scene moves it back to `pending_review`. The new revision is not served as published content until an administrator approves it.

Full Mode allows authorized scene editing and review submission where the relevant owner credential is configured. It does not grant publication approval.
