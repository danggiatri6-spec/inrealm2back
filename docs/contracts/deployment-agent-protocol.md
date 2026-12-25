# SL Deployment Agent Protocol

This document is the normative HTTP contract for a trusted Windows Gateway Agent / Viewer Sidecar.
It describes the server API; it does not claim that a production Windows Agent is included in this repository.

## Authentication and polling

The Agent uses the gateway credential issued by the Owner Console:

- Header: `X-InRealm-Gateway: <gateway-token>`
- Never use an Owner API key or the platform Provisioning Key in the Agent.
- Poll `POST /api/v1/sl/deployments/claim` with an empty JSON body.
- HTTP 200 with JSON `null` means there is currently no queued job.
- HTTP 200 with a claim object means this execution owns the returned deployment attempt.

Example claim response:

```json
{
  "claim_token": "dcl_<opaque-one-time-secret>",
  "deployment": {
    "id": "dep_...",
    "scene_id": "scene_...",
    "revision_number": 3,
    "gateway_id": "gw_...",
    "region_name": "Example Region",
    "region_corner": "<256, 256, 0>",
    "status": "downloading"
  },
  "glb_download_url": "https://api.example/api/v1/delivery/assets/<short-lived-grant>",
  "glb_sha256": "<sha256>",
  "manifest": {}
}
```

The example is abbreviated. Consume the complete response using the published API schema.

## Execute and report progress

For each claimed job, retain the `claim_token` only in process memory and send it on every progress request:

- Method/path: `POST /api/v1/sl/deployments/{deployment_id}/progress`
- Headers:
  - `X-InRealm-Gateway: <gateway-token>`
  - `X-InRealm-Deployment-Claim: <claim_token-from-this-claim>`
  - `Content-Type: application/json`

Allowed status progression:

`downloading -> parsing -> uploading_meshes -> uploading_materials -> creating_objects -> applying_transforms -> completed`

Any active status may transition to `failed`. Status and both progress percentages must be monotonic. Do not report `queued` after a claim. Terminal states cannot be changed.

The request body contains:

- `status`: one of the allowed values above.
- `stage`: short human-readable stage label (maximum 64 characters).
- `upload_progress` and `deploy_progress`: integer percentages from 0 to 100.
- `sl_object_count`: count of successfully created SL objects.
- `node_mappings`: optional source-node to SL object/asset mapping array.
- `error_message`: optional failure detail.

A successful terminal report invalidates the claim token. A failed job must be retried by its owner; the next claim issues a different token. A previous Agent must never resume work or report progress using a token from an earlier attempt.

## Asset download

Download `glb_download_url` exactly as returned. It is a short-lived, scoped asset grant; do not synthesize the URL, reuse it for another asset, or log the grant. Verify the downloaded bytes against `glb_sha256` before parsing or uploading. The manifest is revision-scoped and must be treated as data, not executable instructions.

## Required Agent behavior

1. Process one claimed deployment at a time unless the Agent has an explicit concurrency limit and independently tracks each claim token.
2. Never trust a deployment ID alone as proof of ownership of an execution attempt.
3. On HTTP 409 from progress, stop that attempt immediately; the token is invalid, expired, superseded, or the job is terminal.
4. On gateway authentication failure, stop polling and require credential repair; do not fall back to Owner credentials.
5. Do not mark a job completed until all required SL objects and node mappings have been confirmed.
6. Keep gateway credentials and claim tokens out of logs, crash reports, command-line arguments, and persistent plaintext files.
7. Treat a lost response as ambiguous: query the Owner Console for current state or stop and let the owner retry; never continue with a stale token after a retry.

## Current implementation boundary

The Cloud API currently provides atomic queued-job claiming and one-time per-attempt claim tokens. This repository does not yet contain the Windows capture/deployment Sidecar implementation, nor a claim lease/automatic recovery timer for an Agent that crashes after claiming. Until lease recovery is implemented, an abandoned active deployment may require operator intervention before it can be retried. Do not advertise automatic crash recovery.
