# InRealm2 Cloud documentation

This repository owns the Cloud backend implementation and operational documentation. The public Viewer and SL gateway client artifacts remain in [inrealm2](https://github.com/danggiatri6-spec/inrealm2).

## Documentation map

| Audience | Document | Purpose |
|---|---|---|
| All contributors | [Backend developer guide](development/backend-developer-guide.md) | Architecture, ownership boundaries, API groups, data model, local workflow and test strategy |
| API / Viewer contributors | [HTTP API Contract v1](contracts/http-api-v1.md) | Implementation-aligned endpoint, auth, request/response, error and client behavior reference; includes OpenAPI export/drift-check instructions |
| API / Viewer contributors | [Shared data contract](contracts/shared-data-contract-v1.md) | Shared Scene, manifest, identity, visibility and compatibility rules |
| Asset pipeline | [Scene asset delivery contract](contracts/scene-asset-panorama-delivery-v1.md) | Immutable revisions, asset identity and scoped delivery |
| API / Viewer / Frontend contributors | [Mobile Web Stream Gateway API v1](contracts/mobile-web-stream-gateway-v1.md) | Stream sessions, one-shot view tickets, signaling WebSocket protocol and close codes |
| SL integration | [Region presence API](integrations/sl-region-presence-api-v1.md) | Gateway authentication and SL presence handoff |
| Operators | [Migration and deployment](operations/migration-and-deployment.md) | Production configuration, schema migration and acceptance boundary |
| Storage operators | [Durable upload and blob collector design](operations/durable-upload-intents-and-blob-collector-design.md) | Crash-safe upload intent state machine and report-only orphan review |
| Storage operators | [Content-addressed blob recovery](operations/content-addressed-blob-orphan-recovery.md) | Blob audit and recovery rules |

## Source-of-truth boundaries

- Backend behavior is defined by the implementation and its tests in this repository.
- Shared API and manifest compatibility is described by the contract documents. Update contracts when behavior changes.
- Viewer implementation and browser deployment details live in the [Viewer repository](https://github.com/danggiatri6-spec/inrealm2), including its [developer guide](https://github.com/danggiatri6-spec/inrealm2/blob/fix/viewer-cloud-api-origin/docs/viewer/developer-guide.md).
- Never put owner API keys, provisioning keys, gateway tokens, object-store credentials or customer data in public source, logs or Viewer assets.

## Status discipline

The migration branch is a review baseline, not a production deployment. A passing CI suite does not prove managed PostgreSQL/Redis/S3 provisioning, deployed cross-origin browser behavior, backup restoration, load capacity or production security review. Track those gates in the migration/deployment runbook and the migration PR.
