# Mobile Web Stream Gateway API v1

Status: implementation contract for the **Streaming Gateway** slice of
`docs/contracts/mobile-web-stream-v1.md` (Companion protocol). It covers phase 1
(video only: PC capture -> WebRTC -> phone browser playback) and the phase 2
control plane (sessions, short-lived revocable view credentials, signaling,
reconnect). Audio, touch control and quality negotiation are explicitly out of
scope for v1.0 of this document.

The Viewer-side capture/encode peer is an external **Stream Sidecar** process
(see `hybridworld/companion/sidecar/` in the Viewer repository). The Firestorm
Viewer itself never links WebRTC, FFmpeg or codec libraries and never exposes a
public listener; that invariant from `mobile-web-stream-v1.md` is unchanged.

## 1. Roles and credentials

| Credential | Header / transport | Issued to | Lifetime | Storage |
|---|---|---|---|---|
| Owner API key | `X-API-Key` or `Authorization: Bearer` | Owner console / Sidecar operator | existing owner credential lifecycle | SHA-256 hash in `owner_credentials` |
| Publisher token | `X-InRealm-Stream-Publisher` (HTTP) or first `hello` message (WebSocket) | Stream Sidecar on the PC | Session lifetime; revoked when the session is closed | SHA-256 hash in `stream_sessions.publisher_token_hash`; raw value returned once at creation |
| View ticket | URL fragment `#t=<ticket>` of the watch link | Human sharing the link (QR / message) | `INREALM_STREAM_TICKET_TTL` (default 120 s), single use | SHA-256 hash in `stream_view_tickets.ticket_hash` |
| View credential | First `hello` message on the signaling WebSocket | Phone browser, after redeeming a ticket | `INREALM_STREAM_CREDENTIAL_TTL` (default 900 s), capped at session expiry | SHA-256 hash in `stream_view_credentials.credential_hash` |

Rules:

- No long-lived secret (Owner API key, publisher token, provisioning secret)
  is ever placed in a web page, URL, query string or QR code. The watch link
  only carries a one-time view ticket in the URL **fragment**, which browsers do
  not send to the static host.
- The watch page keeps the view credential in memory (and `sessionStorage` for
  reload/back-button resilience only); it never writes it to `localStorage`.
- All ticket/credential lookups are by hash and compare with constant-time
  checks where raw values are compared at all.
- A ticket is redeemed at most once (atomic conditional update). Issuing a new
  ticket for a session revokes every earlier unredeemed ticket of that session.
- Revoking viewers (`POST .../revoke-viewers`) marks every outstanding ticket
  and view credential of the session revoked, bumps `viewers_revoked_at`, and
  the gateway closes all connected watcher sockets. Reconnect with an old view
  credential is rejected.
- Closing a session rejects new tickets/redemptions, closes publisher and
  watcher sockets, and rejects further signaling.

## 2. Session state machine

`pending` (created, no publisher connected) -> `live` (publisher WebSocket
authenticated) -> `pending` (publisher disconnected, watchers may stay
connected and wait for reconnect) -> `ended` (explicit close or expiry).

- A session expires `INREALM_STREAM_SESSION_TTL` seconds after creation
  (default 43200). Expired sessions behave as `ended`.
- `max_watchers` is fixed at creation: 1..4, default `INREALM_STREAM_MAX_WATCHERS`
  (default 1). The gateway rejects (close code 4409) connections beyond the
  limit; it counts connected watcher sockets, not issued credentials.
- Sessions are tenant-scoped: an owner only sees and controls own sessions.

## 3. HTTP endpoints

Base path `/api/v1/stream`. Errors use FastAPI `{"detail": "..."}` for auth and
ticket failures. Ticket/credential failures are deliberately generic (`404
Invalid or expired ticket`), so a guessed ticket cannot be distinguished from
an expired one.

| Method and path | Auth | Request | Success | Purpose |
|---|---|---|---|---|
| `POST /api/v1/stream/sessions` | Owner | `StreamSessionCreate` | 201 `StreamSessionCreated` | Create session; returns `publisher_token` once |
| `GET /api/v1/stream/sessions` | Owner | none | 200 `StreamSessionOut[]` | List caller's sessions, newest first |
| `GET /api/v1/stream/sessions/{session_id}` | Owner | none | 200 `StreamSessionOut` | Status, presets, live watcher count |
| `POST /api/v1/stream/sessions/{session_id}/view-tickets` | Owner or Publisher | none | 201 `StreamViewTicketOut` | Issue one-shot watch link (`watch_url` = `<viewer-base>/watch/#t=<ticket>`) |
| `POST /api/v1/stream/sessions/{session_id}/revoke-viewers` | Owner or Publisher | none | 200 `StreamRevokeOut` | Revoke tickets + credentials, disconnect watchers |
| `POST /api/v1/stream/sessions/{session_id}/close` | Owner or Publisher | none | 200 `StreamSessionOut` | End session and disconnect everyone |
| `POST /api/v1/stream/tickets/{ticket}/redeem` | Ticket | none | 200 `StreamRedeemOut` | Exchange a ticket for a view credential + signaling config |
| `WS /api/v1/stream/sessions/{session_id}/signal` | First `hello` message | JSON envelope | JSON envelope | WebRTC signaling relay |

### 3.1 Schemas

`StreamSessionCreate`

```json
{"quality_preset": "480p24", "max_watchers": 1}
```

`quality_preset` is one of `480p24` | `540p30` | `720p30` (Companion
`StreamQualityPreset` values; `idle5` is a runtime throttle, not a session
preset). `max_watchers` is an integer 1..4.

`StreamSessionCreated` / `StreamSessionOut`

```json
{
  "id": "ss_...",
  "status": "pending",
  "quality_preset": "480p24",
  "max_watchers": 1,
  "connected_watchers": 0,
  "created_at": "2026-12-24T12:00:00Z",
  "activated_at": null,
  "ended_at": null,
  "expires_at": "2026-12-25T00:00:00Z"
}
```

`StreamSessionCreated` additionally carries `publisher_token` (string, shown
once). `StreamSessionOut` never contains token hashes.

`StreamViewTicketOut`

```json
{"ticket": "svt_...", "expires_at": "...", "watch_url": "https://viewer.example/watch/#t=svt_..."}
```

`StreamRevokeOut`

```json
{"session_id": "ss_...", "revoked_at": "..."}
```

`StreamRedeemOut`

```json
{
  "session_id": "ss_...",
  "status": "live",
  "quality_preset": "480p24",
  "view_credential": "svc_...",
  "credential_expires_at": "...",
  "signaling_url": "wss://api.example/api/v1/stream/sessions/ss_.../signal",
  "ice_servers": [{"urls": ["turns:turn.example:5349"], "username": "...", "credential": "..."}]
}
```

`ice_servers` is the RTCIceServer-compatible list from
`INREALM_STREAM_ICE_SERVERS` (JSON array; empty by default in development,
mandatory in production). The watch page only connects to a `signaling_url` whose host matches the
configured Cloud API origin or an explicit `signalingOrigins` entry in
`web/config.js` (and whose path is `/api/v1/stream/sessions/{id}/signal`), so a
tampered response cannot send the view credential to an arbitrary host.
`signaling_url` is derived from `INREALM_PUBLIC_BASE_URL`
by switching `https` -> `wss` / `http` -> `ws`.

## 4. Signaling WebSocket protocol

Envelope is identical to the Companion envelope: `{"v":1,"type":"name","payload":{}}`
(`v` must be integer `1`). Text frames only, UTF-8 JSON, one message per frame.
Maximum message size is 64 KiB for SDP messages and 16 KiB for every other
message. Per-connection rate limit is 120 messages per 10 seconds. Violations
close the socket with code 1008.

### 4.1 Handshake

The client must send `hello` as the first frame within 5 seconds of connecting.
Credentials never appear in the URL.

```json
{"v":1,"type":"hello","payload":{"role":"publisher","credential":"<publisher_token>"}}
{"v":1,"type":"hello","payload":{"role":"watcher","credential":"<view_credential>"}}
```

Server replies `hello_ok`:

```json
{"v":1,"type":"hello_ok","payload":{
  "role":"watcher","session_id":"ss_...","status":"live",
  "watcher_id":"svc_...",
  "ice_servers":[],"heartbeat_seconds":20}}
```

`watcher_id` equals the view credential id; it is only an in-band routing id
and grants nothing by itself. After `hello_ok` the publisher immediately
receives `watcher_joined` for every watcher that is already connected; each
new watcher connection triggers `watcher_joined` on the publisher.

### 4.2 Publisher -> watcher relay

| Type | Payload | Meaning |
|---|---|---|
| `offer` | `{"to":"<watcher_id>","sdp":"v=0..."}` | SDP offer for the peer connection that serves `to` |
| `ice` | `{"to":"<watcher_id>","candidate":{...}\|null}` | Trickled candidate (null = end of candidates) |
| `bye` | `{"to":"<watcher_id>"}` | Publisher closed that peer connection |
| `set_quality_result` | `{"to":"<watcher_id>","preset":"...","applied":true}` | Optional acknowledgement (phase 3) |

`to` must name a watcher currently connected to the same session; otherwise
the server drops the message and answers the publisher with
`{"type":"error","payload":{"code":"unknown_watcher"}}`.

### 4.3 Watcher -> publisher relay

| Type | Payload | Meaning |
|---|---|---|
| `answer` | `{"sdp":"v=0..."}` | SDP answer to the publisher's offer |
| `ice` | `{"candidate":{...}\|null}` | Trickled candidate toward publisher |
| `set_quality` | `{"preset":"480p24\|540p30\|720p30"}` | Request a capture preset (phase 3; publisher may ignore) |
| `bye` | `{}` | Watcher is leaving |

The server forwards to the publisher with the authenticated sender attached:
`{"v":1,"type":"answer","payload":{"from":"<watcher_id>","sdp":"..."}}`.
The `from` value is always stamped by the server; a client-supplied `from` is
never trusted.

### 4.4 Server events

| Type | To | Payload |
|---|---|---|
| `hello_ok` | client | see above |
| `watcher_joined` | publisher | `{"watcher_id":"..."}` |
| `watcher_left` | publisher | `{"watcher_id":"..."}` |
| `publisher_left` | watchers | `{}` (publisher socket dropped; wait for reconnect) |
| `publisher_joined` | watchers | `{}` (expect a fresh offer) |
| `viewers_revoked` | watchers | `{"reason":"revoked"}` then close 4401 |
| `session_ended` | publisher + watchers | `{"reason":"closed"\|"expired"}` then close 4410 |
| `pong` | client | echoes `{}` of a client `ping` |
| `error` | client | `{"code":"...","message":"..."}` (non-fatal) |

### 4.5 Close codes

| Code | Meaning |
|---|---|
| 1008 | Protocol violation: malformed JSON, bad envelope, oversized message, rate limit |
| 4401 | Missing/invalid/revoked credential, or `viewers_revoked` |
| 4404 | Session or ticket unknown |
| 4408 | `hello` not received within 5 s |
| 4409 | Too many watchers (or invalid role) |
| 4410 | Session ended or expired |
| 4000 | Publisher connection replaced by a newer publisher connection (old socket only) |

### 4.6 Media path

Media is peer-to-peer (or via the configured TURN relay). The gateway never
receives, records, transcodes or stores RTP/SRTP media. For each connected
watcher the publisher creates one `RTCPeerConnection` with a single video
track (VP8 baseline for phase 1) and sends an `offer` addressed to that
watcher id. Watchers are receive-only: they answer with a recvonly transceiver
and never attach local tracks.

## 5. Configuration

| Variable | Default | Meaning |
|---|---|---|
| `INREALM_STREAM_TICKET_TTL` | `120` | View ticket lifetime (seconds) |
| `INREALM_STREAM_CREDENTIAL_TTL` | `900` | View credential lifetime (seconds) |
| `INREALM_STREAM_SESSION_TTL` | `43200` | Maximum session lifetime (seconds) |
| `INREALM_STREAM_MAX_WATCHERS` | `1` | Default watcher limit (1..4) |
| `INREALM_STREAM_ICE_SERVERS` | `[]` | JSON array of RTCIceServer objects handed to publisher and watchers |
| `INREALM_STREAM_HELLO_TIMEOUT` | `5` | Seconds allowed before `hello` |
| `INREALM_STREAM_HEARTBEAT_SECONDS` | `20` | Interval between relayed `ping`/`pong` frames |
| `INREALM_STREAM_WATCHER_IDLE_SECONDS` | `60` | A watcher that sends no frame for this long is closed with `heartbeat_timeout` and its slot is freed |

In production (`INREALM_ENV=production`) at least one ICE server entry is
required and its `urls` must use `stun:`/`turns:` (plain `turn:` and `stun`
over TCP-only are rejected for browser capture over the public Internet).
When `INREALM_REDIS_URL` (or `REDIS_URL`) is configured the hub fans events
out through Redis pub/sub, so multiple workers / replicas can relay to each
other. Without it the hub is in-process and production must run a single
signaling worker. Watcher slots are tracked in Redis (sorted set of expiry timestamps plus a
watcher-to-instance hash) with an atomic Lua join script. If Redis is
unavailable during registration the gateway fails closed with close code
`1013` (`signaling_capacity_unavailable`) so the client retries later instead
of admitting an uncounted watcher. The pub/sub reader reconnects with backoff
after a dropped Redis connection. Publishers and watchers both send
application `ping` (any frame refreshes presence).

## 6. Acceptance criteria for v1

1. Owner creates a session and receives a publisher token exactly once.
2. Unauthenticated or non-owner callers cannot create, list, read, issue
   tickets, revoke or close another owner's session.
3. A watch ticket redeems exactly once; expired, reused, revoked and
   unknown tickets all return the same generic 404.
4. A watcher WebSocket without a valid view credential is closed with 4401; a
   watcher over `max_watchers` is closed with 4409; a guessed session id
   cannot be watched without a ticket redeemed from that session.
5. Publisher `offer`/`ice` reach only the addressed watcher; watcher
   `answer`/`ice` reach only the publisher with a server-stamped `from`.
6. `revoke-viewers` disconnects watchers immediately and invalidates their
   credential; `close` disconnects everyone and prevents further signaling.
7. Phone watch page plays the relayed video without any long-lived secret,
   supports mute/fullscreen and reconnects with backoff while the credential
   is still valid.
8. Authorization, session state and watcher registration are serialized under
   a per-session lock: a `revoke-viewers` or `close` that commits while a
   WebSocket `hello` is in flight still kicks the watcher with 4401/4410 and
   no watcher remains registered for an ended or revoked session.
9. An idle watcher (no frames for `INREALM_STREAM_WATCHER_IDLE_SECONDS`) is
   closed with `error{code: "heartbeat_timeout"}` + close code 1001, emits
   `watcher_left`, and frees its slot for a new watcher.
10. With Redis configured, a publisher connected to worker A and a watcher
    connected to worker B complete `watcher_joined`, offer/answer/ICE relay,
    `revoke-viewers` and `close` across workers without echoing bus events.


## Mobile touch control extension (2026-12-24, task A phase 4)

Session capability `allow_control` (boolean, default `false`):

- `POST /api/v1/stream/sessions` accepts `allow_control` (default `false`). Returned in session responses and in ticket redeem responses so the mobile `/watch` page only renders touch controls when enabled.
- `PATCH /api/v1/stream/sessions/{id}/control` (`{"allow_control": bool}`, authorized by publisher token or owning Owner API key) toggles control live. Connected watchers receive `control_state` `{"allow_control": bool}` and connected watcher permissions update immediately on all workers via Redis bus event `control_mode`.

### Watcher -> Publisher: `control`

```json
{"v": 1, "type": "control", "payload": {"command": "move", "args": {"x": 0.5, "y": -0.25, "run": false, "fly": false, "stand_up": false}, "seq": 12}}
```

- Strict command allowlist: `move`, `camera`, `tap_pick`, `object_action`, `send_chat`, `toggle_inrealm`. No build/upload/delete/publish/rezz/create/link/pay command type exists. Remote `object_action.action` is restricted to `touch` or `sit`.
- Numeric ranges and bool types match `inrealm_companion_bridge.cpp`; `send_chat.text` is 1..1024 chars without CR/LF/NUL, `channel` is `""`, `"local"` or integer string. Unknown args fields and caller-supplied `from`/`to` are stripped; server stamps `"from": <watcher_id>` in the publisher-bound payload.
- Permission check: session and watcher must have `allow_control == true`, else non-fatal `error` `control_disabled` (video signaling continues).
- Rate limit: per-watcher token bucket (`INREALM_STREAM_CONTROL_MAX_PER_SEC` default 30/s, `INREALM_STREAM_CONTROL_BURST` default 60). Excess frames get non-fatal `control_rate_limited` errors and do not trip the generic signaling socket close. Rejections never close the watch WebSocket.

### Publisher -> Watcher: `control_event`

```json
{"v": 1, "type": "control_event", "payload": {"to": "view_...", "event_type": "pick_result", "data": {}}}
```

`event_type` in `pick_result`, `world_state`, `chat_event`, `control_ack`; `data` is a JSON object (max 8 KiB, finite numbers only). Omit `to` to broadcast to all session watchers (works over the Redis multi-worker bus via `broadcast_to_watchers`).
