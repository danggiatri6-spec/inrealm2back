# SL Region Presence API (v1)

## Endpoint

`POST /api/v1/sl/region-presence`

The endpoint is called by an LSL region gateway when an avatar is first observed in the region. It returns a short-lived, visitor-scoped Scene preview URL. Only `unlisted` and `public` Scenes may be handed off; `private` Scenes remain inaccessible through visitor presence even when published and bound.

## Request

Headers:

- `Content-Type: application/json`
- `X-InRealm-Gateway: <unique-revocable-gateway-token>`

Body:

```json
{
  "region_name": "Example Region",
  "region_corner": "<x, y, z>",
  "gateway_owner_id": "00000000-0000-0000-0000-000000000000",
  "avatar_id": "00000000-0000-0000-0000-000000000000"
}
```

The gateway token identifies the configured gateway. The region name and region corner select the matching enabled Region Binding; they are routing selectors, not authentication. Exact region bindings take precedence over intentionally blank wildcard fields. Numeric vector formatting is normalized so LSL values such as `<256.000000, 512.000000, 0.000000>` match equivalent values entered without trailing zeroes. The avatar UUID is an external SL identifier and must not be treated as proof that the visitor owns an InRealm account. The backend stores only its SHA-256 digest in the short-lived preview-ticket row; the raw UUID is returned to the LSL gateway only for its viewer prompt and is not retained in the database. The gateway_owner_id is currently informational and is not an authorization factor.

## Success response

HTTP 200:

```json
{
  "avatar_id": "00000000-0000-0000-0000-000000000000",
  "url": "https://viewer.example.com/preview/SHORT_LIVED_TICKET"
}
```

The response URL must:

- use HTTPS;
- open a read-only Scene preview, never an enterable world;
- contain a short-lived, single-purpose ticket;
- be scoped to the requested visitor and configured region/Scene;
- expire quickly and be rate-limited.

The LSL gateway passes the URL to `llLoadURL`. The SL Viewer asks the user to confirm opening it. The backend must not assume that the URL was opened.

## Error responses

- `400`: invalid request.
- `401`: missing, invalid, or revoked gateway token.
- `404`: gateway has no published Scene mapping.
- `429`: visitor or gateway rate limit exceeded.
- `503`: production rate-limiting service unavailable; the backend fails closed.
- `5xx`: temporary service failure.

Do not return internal storage URLs, credentials, private Scene metadata, or reusable account tokens.

## Backend responsibilities

1. Validate and resolve the gateway token.
2. Resolve the configured region/gateway to one published Scene.
3. Apply the Scene's visibility and access policy.
4. Rate-limit repeated visitor requests.
5. Mint a short-lived read-only preview ticket.
6. Return the visitor UUID and preview URL.

## Important platform constraints

- LSL cannot silently open an external browser or force a viewer to accept a URL. `llLoadURL` displays a confirmation prompt.
- A region-wide presence poll is used in the prototype; the script must be placed in a region where scripts are permitted and must be tested against SL's current LSL runtime limits.
- LSL source cannot safely conceal a shared platform secret. Use a unique, revocable credential per gateway, restrict script/object permissions, and provide rotation/revocation.
- The initial implementation is presence detection and browser handoff only. It does not render InRealm content inside the SL Viewer.
