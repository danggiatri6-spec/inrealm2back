"""In-process WebRTC signaling hub for Mobile Web Stream (v1).

The hub only relays small JSON signaling messages between the Stream Sidecar
(publisher) and phone browsers (watchers). It never sees, buffers or stores
media. Live sockets are process-local; see the gateway contract for the
multi-process production note.
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any

ENVELOPE_VERSION = 1
MAX_SDP_BYTES = 64 * 1024
MAX_CONTROL_BYTES = 16 * 1024
RATE_WINDOW_SECONDS = 10.0
RATE_MAX_MESSAGES = 120
HEARTBEAT_SECONDS = 20

CLOSE_POLICY_VIOLATION = 1008
CLOSE_UNAUTHORIZED = 4401
CLOSE_NOT_FOUND = 4404
CLOSE_HELLO_TIMEOUT = 4408
CLOSE_TOO_MANY_WATCHERS = 4409
CLOSE_SESSION_ENDED = 4410
CLOSE_PUBLISHER_REPLACED = 4000

QUALITY_PRESETS = frozenset({"480p24", "540p30", "720p30"})
PUBLISHER_RELAY_TYPES = frozenset({"offer", "ice", "bye", "set_quality_result"})
WATCHER_RELAY_TYPES = frozenset({"answer", "ice", "set_quality", "bye"})
CANDIDATE_KEYS = frozenset({"candidate", "sdpMid", "sdpMLineIndex", "usernameFragment"})
MAX_CANDIDATE_BYTES = 4096
MAX_SDP_BYTES_FIELD = MAX_SDP_BYTES
MAX_ID_BYTES = 160


class SignalingError(Exception):
    """A recoverable protocol violation; the router maps it to an error frame."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code
        self.message = message or code


def _reject_constant(value: str) -> Any:
    raise ValueError(f"Non-finite JSON constant: {value}")


def encode_envelope(message_type: str, payload: dict[str, Any]) -> str:
    return json.dumps(
        {"v": ENVELOPE_VERSION, "type": message_type, "payload": payload},
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def parse_envelope(raw: str) -> tuple[str, dict[str, Any]]:
    """Validate the shared Companion envelope and size limits.

    Raises SignalingError with code ``invalid_envelope`` or ``message_too_large``.
    """
    if not isinstance(raw, str) or not raw:
        raise SignalingError("invalid_envelope", "Message must be a non-empty text frame")
    size = len(raw.encode("utf-8"))
    if size > MAX_SDP_BYTES:
        raise SignalingError("message_too_large", "Signaling message exceeds 64 KiB")
    try:
        document = json.loads(raw, parse_constant=_reject_constant)
    except (ValueError, TypeError):
        raise SignalingError("invalid_envelope", "Malformed JSON")
    if not isinstance(document, dict):
        raise SignalingError("invalid_envelope", "Envelope must be an object")
    version = document.get("v")
    message_type = document.get("type")
    payload = document.get("payload")
    if isinstance(version, bool) or not isinstance(version, int) or version != ENVELOPE_VERSION:
        raise SignalingError("invalid_envelope", "Unsupported envelope version")
    if not isinstance(message_type, str) or not message_type or len(message_type) > 32:
        raise SignalingError("invalid_envelope", "Invalid message type")
    if not isinstance(payload, dict):
        raise SignalingError("invalid_envelope", "payload must be an object")
    if message_type not in {"offer", "answer"} and size > MAX_CONTROL_BYTES:
        raise SignalingError("message_too_large", "Control message exceeds 16 KiB")
    return message_type, payload


def _valid_candidate(value: Any) -> bool:
    if value is None:
        return True
    if not isinstance(value, dict) or not set(value).issubset(CANDIDATE_KEYS):
        return False
    candidate = value.get("candidate")
    if not isinstance(candidate, str) or len(candidate.encode("utf-8")) > MAX_CANDIDATE_BYTES:
        return False
    sdp_mid = value.get("sdpMid")
    if sdp_mid is not None and not isinstance(sdp_mid, str):
        return False
    index = value.get("sdpMLineIndex")
    if index is not None and (isinstance(index, bool) or not isinstance(index, int) or index < 0 or index > 64):
        return False
    fragment = value.get("usernameFragment")
    return fragment is None or isinstance(fragment, str)


def _valid_sdp(payload: dict[str, Any]) -> str | None:
    sdp = payload.get("sdp")
    if not isinstance(sdp, str) or not sdp.startswith("v=0") or len(sdp.encode("utf-8")) > MAX_SDP_BYTES_FIELD:
        return None
    return sdp


def _watcher_target(payload: dict[str, Any]) -> str:
    target = payload.get("to")
    if not isinstance(target, str) or not target or len(target) > MAX_ID_BYTES:
        raise SignalingError("unknown_watcher", "Missing or invalid 'to' watcher id")
    return target


@dataclass
class Connection:
    ws: Any
    role: str
    session_id: str
    client_id: str  # "publisher" or the view credential id
    closed: bool = False
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    window_started: float = field(default_factory=time.monotonic)
    window_count: int = 0

    def allow_message(self) -> bool:
        now = time.monotonic()
        if now - self.window_started >= RATE_WINDOW_SECONDS:
            self.window_started = now
            self.window_count = 0
        self.window_count += 1
        return self.window_count <= RATE_MAX_MESSAGES

    async def send(self, message_type: str, payload: dict[str, Any]) -> bool:
        if self.closed:
            return False
        try:
            async with self.send_lock:
                await self.ws.send_text(encode_envelope(message_type, payload))
            return True
        except Exception:
            self.closed = True
            return False

    async def close(self, code: int, reason: str) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            async with self.send_lock:
                await self.ws.close(code=code, reason=reason)
        except Exception:
            pass


@dataclass
class _Channel:
    publisher: Connection | None = None
    watchers: dict[str, Connection] = field(default_factory=dict)


class SignalingHub:
    """Routes signaling between one publisher and up to N watchers per session."""

    def __init__(self) -> None:
        self._channels: dict[str, _Channel] = {}

    def watcher_count(self, session_id: str) -> int:
        channel = self._channels.get(session_id)
        return len(channel.watchers) if channel else 0

    def publisher_connected(self, session_id: str) -> bool:
        channel = self._channels.get(session_id)
        return bool(channel and channel.publisher and not channel.publisher.closed)

    def _channel(self, session_id: str) -> _Channel:
        channel = self._channels.get(session_id)
        if channel is None:
            channel = _Channel()
            self._channels[session_id] = channel
        return channel

    def _gc(self, session_id: str) -> None:
        channel = self._channels.get(session_id)
        if channel and channel.publisher is None and not channel.watchers:
            self._channels.pop(session_id, None)

    async def register_publisher(self, session_id: str, ws: Any) -> Connection:
        conn = Connection(ws=ws, role="publisher", session_id=session_id, client_id="publisher")
        channel = self._channel(session_id)
        previous = channel.publisher
        existing_watchers = list(channel.watchers.values())
        channel.publisher = conn
        if previous is not None and previous is not conn:
            await previous.send("error", {"code": "publisher_replaced", "message": "A newer publisher connection took over"})
            await previous.close(CLOSE_PUBLISHER_REPLACED, "publisher_replaced")
        return conn, existing_watchers

    async def register_watcher(self, session_id: str, watcher_id: str, ws: Any, max_watchers: int) -> Connection | None:
        channel = self._channel(session_id)
        # Drop stale watcher sockets that already failed to send before counting.
        if len(channel.watchers) >= max_watchers:
            return None
        conn = Connection(ws=ws, role="watcher", session_id=session_id, client_id=watcher_id)
        channel.watchers[watcher_id] = conn
        if channel.publisher is not None and not channel.publisher.closed:
            await channel.publisher.send("watcher_joined", {"watcher_id": watcher_id})
        return conn

    async def notify_publisher_joined(self, session_id: str) -> None:
        channel = self._channels.get(session_id)
        if not channel:
            return
        for watcher in list(channel.watchers.values()):
            await watcher.send("publisher_joined", {})

    async def relay_from_publisher(self, conn: Connection, message_type: str, payload: dict[str, Any]) -> None:
        channel = self._channels.get(conn.session_id)
        if not channel or channel.publisher is not conn:
            await conn.send("error", {"code": "not_publisher", "message": "Connection is not the active publisher"})
            return
        if message_type not in PUBLISHER_RELAY_TYPES:
            raise SignalingError("unknown_message_type", f"Publisher cannot send '{message_type}'")
        target_id = _watcher_target(payload)
        target = channel.watchers.get(target_id)
        if target is None or target.closed:
            await conn.send("error", {"code": "unknown_watcher", "message": "Watcher is not connected to this session"})
            return
        if message_type == "offer":
            sdp = _valid_sdp(payload)
            if sdp is None:
                raise SignalingError("invalid_offer", "offer requires an SDP starting with v=0")
            await target.send("offer", {"sdp": sdp})
        elif message_type == "ice":
            if "candidate" not in payload or not _valid_candidate(payload.get("candidate")):
                raise SignalingError("invalid_candidate", "ice requires candidate object or null")
            await target.send("ice", {"candidate": payload.get("candidate")})
        elif message_type == "bye":
            await target.send("bye", {})
        else:  # set_quality_result
            preset = payload.get("preset")
            applied = payload.get("applied")
            if preset not in QUALITY_PRESETS or not isinstance(applied, bool):
                raise SignalingError("invalid_quality", "set_quality_result requires preset and boolean applied")
            await target.send("set_quality_result", {"preset": preset, "applied": applied})

    async def relay_from_watcher(self, conn: Connection, message_type: str, payload: dict[str, Any]) -> None:
        channel = self._channels.get(conn.session_id)
        if not channel or channel.watchers.get(conn.client_id) is not conn:
            await conn.send("error", {"code": "not_watcher", "message": "Watcher is no longer attached"})
            return
        if message_type not in WATCHER_RELAY_TYPES:
            raise SignalingError("unknown_message_type", f"Watcher cannot send '{message_type}'")
        publisher = channel.publisher
        if publisher is None or publisher.closed:
            await conn.send("error", {"code": "publisher_unavailable", "message": "Publisher is not connected"})
            return
        if message_type == "answer":
            sdp = _valid_sdp(payload)
            if sdp is None:
                raise SignalingError("invalid_answer", "answer requires an SDP starting with v=0")
            await publisher.send("answer", {"from": conn.client_id, "sdp": sdp})
        elif message_type == "ice":
            if "candidate" not in payload or not _valid_candidate(payload.get("candidate")):
                raise SignalingError("invalid_candidate", "ice requires candidate object or null")
            await publisher.send("ice", {"from": conn.client_id, "candidate": payload.get("candidate")})
        elif message_type == "set_quality":
            preset = payload.get("preset")
            if preset not in QUALITY_PRESETS:
                raise SignalingError("invalid_quality", "set_quality preset is not supported")
            await publisher.send("set_quality", {"from": conn.client_id, "preset": preset})
        else:  # bye
            await publisher.send("bye", {"from": conn.client_id})

    async def unregister(self, conn: Connection) -> None:
        channel = self._channels.get(conn.session_id)
        if not channel:
            return
        conn.closed = True
        if conn.role == "publisher" and channel.publisher is conn:
            channel.publisher = None
            for watcher in list(channel.watchers.values()):
                await watcher.send("publisher_left", {})
        elif conn.role == "watcher" and channel.watchers.get(conn.client_id) is conn:
            channel.watchers.pop(conn.client_id, None)
            if channel.publisher is not None and not channel.publisher.closed:
                await channel.publisher.send("watcher_left", {"watcher_id": conn.client_id})
        self._gc(conn.session_id)

    async def disconnect_watchers(self, session_id: str, reason: str = "revoked") -> None:
        channel = self._channels.get(session_id)
        if not channel:
            return
        watchers = list(channel.watchers.values())
        channel.watchers.clear()
        for watcher in watchers:
            await watcher.send("viewers_revoked", {"reason": reason})
            await watcher.close(CLOSE_UNAUTHORIZED, "viewers_revoked")
            if channel.publisher is not None and not channel.publisher.closed:
                # The publisher must tear down its peer for the revoked watcher.
                await channel.publisher.send("watcher_left", {"watcher_id": watcher.client_id})

    async def end_session(self, session_id: str, reason: str = "closed") -> None:
        channel = self._channels.pop(session_id, None)
        if not channel:
            return
        if channel.publisher is not None:
            await channel.publisher.send("session_ended", {"reason": reason})
            await channel.publisher.close(CLOSE_SESSION_ENDED, "session_ended")
        for watcher in list(channel.watchers.values()):
            await watcher.send("session_ended", {"reason": reason})
            await watcher.close(CLOSE_SESSION_ENDED, "session_ended")
        channel.watchers.clear()


# Process-wide singleton used by the stream router.
signaling_hub = SignalingHub()