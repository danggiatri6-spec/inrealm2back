"""WebRTC signaling hub for Mobile Web Stream (v1).

The hub only relays small JSON signaling messages between the Stream Sidecar
(publisher) and phone browsers (watchers). It never sees, buffers or stores
media.

Two deployments are supported:

* **Single process** (default, no ``INREALM_REDIS_URL``): connections live in
  process-local channels.
* **Multiple workers / instances** (``RedisSignalingHub``): each worker keeps
  its own sockets and shares watcher/publisher presence plus relay events over
  Redis Pub/Sub, so a publisher connected to worker A and a watcher connected
  to worker B can still complete offer/answer/ICE.

Lifecycle rules:

* Registration happens under a per-session lock and callers must re-check the
  session/credential state from the database while holding it (see the router).
  ``revoke-viewers`` and ``close`` also take that lock, so a connection can not
  slip in between a revocation and the disconnect sweep.
* Publishers and watchers must send application ``ping`` frames (or any
  signaling frame) at least once per ``WATCHER_IDLE_SECONDS``. Idle sockets
  are closed; stale publishers are unregistered and notify attached watchers.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from ..config import (
    REDIS_URL,
    STREAM_CONTROL_BURST,
    STREAM_CONTROL_MAX_PER_SEC,
    STREAM_HEARTBEAT_SECONDS,
    STREAM_WATCHER_IDLE_SECONDS,
)

ENVELOPE_VERSION = 1
MAX_SDP_BYTES = 64 * 1024
MAX_CONTROL_BYTES = 16 * 1024
RATE_WINDOW_SECONDS = 10.0
RATE_MAX_MESSAGES = 120
HEARTBEAT_SECONDS = STREAM_HEARTBEAT_SECONDS
WATCHER_IDLE_SECONDS = STREAM_WATCHER_IDLE_SECONDS

CLOSE_POLICY_VIOLATION = 1008
CLOSE_UNAUTHORIZED = 4401
CLOSE_NOT_FOUND = 4404
CLOSE_HELLO_TIMEOUT = 4408
CLOSE_TOO_MANY_WATCHERS = 4409
CLOSE_SESSION_ENDED = 4410
CLOSE_PUBLISHER_REPLACED = 4000
CLOSE_HEARTBEAT_TIMEOUT = 1001

QUALITY_PRESETS = frozenset({"480p24", "540p30", "720p30", "portrait480p24", "portrait720p30"})
PUBLISHER_RELAY_TYPES = frozenset({"offer", "ice", "bye", "set_quality_result", "set_mode_result", "set_viewport_result", "control_event"})
WATCHER_RELAY_TYPES = frozenset({"answer", "ice", "set_quality", "set_mode", "set_viewport", "bye", "control"})
MOBILE_CONTROL_COMMANDS = frozenset({"move", "camera", "tap_pick", "object_action", "send_chat", "request_friends"})
MOBILE_CHAT_COMMANDS = frozenset({"send_chat", "request_friends"})
MOBILE_OBJECT_ACTIONS = frozenset({"touch", "sit", "pay"})
MOBILE_CONTROL_EVENTS = frozenset({"pick_result", "world_state", "chat_event", "control_ack", "media_capabilities", "friends_list", "im_message"})
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_CHAT_CHANNEL_RE = re.compile(r"^-?\d{1,9}$")
CANDIDATE_KEYS = frozenset({"candidate", "sdpMid", "sdpMLineIndex", "usernameFragment"})
MAX_CANDIDATE_BYTES = 4096
MAX_SDP_BYTES_FIELD = MAX_SDP_BYTES
MAX_ID_BYTES = 160

REDIS_SIGNAL_CHANNEL = "inrealm:stream:signal"
REDIS_KEY_PREFIX = "inrealm:stream"

# Compare-and-act scripts prevent an old publisher connection from refreshing
# or deleting a newer publisher's lease during reconnect/replacement races.
_PUBLISHER_TOUCH_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[2]))
end
return 0
"""
_PUBLISHER_CLEAR_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""

# Atomically prune expired watcher entries, check capacity and add a watcher.
# KEYS: watchers zset, watcher->instance hash. ARGV: now_ms, max_watchers,
# expires_at_ms, watcher_id, instance_id, key_ttl_ms.
_WATCHER_JOIN_SCRIPT = """
local now_ms = tonumber(ARGV[1])
local max_watchers = tonumber(ARGV[2])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now_ms)
if redis.call('ZCARD', KEYS[1]) >= max_watchers then
    return 0
end
redis.call('ZADD', KEYS[1], tonumber(ARGV[3]), ARGV[4])
redis.call('HSET', KEYS[2], ARGV[4], ARGV[5])
local ttl_ms = tonumber(ARGV[6])
redis.call('PEXPIRE', KEYS[1], ttl_ms)
redis.call('PEXPIRE', KEYS[2], ttl_ms)
return 1
"""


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
    allow_control: bool = False
    closed: bool = False
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    window_started: float = field(default_factory=time.monotonic)
    window_count: int = 0
    last_seen: float = field(default_factory=time.monotonic)
    control_tokens: float = float(STREAM_CONTROL_BURST)
    control_last_refill: float = field(default_factory=time.monotonic)

    def allow_message(self) -> bool:
        now = time.monotonic()
        self.last_seen = now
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
    allow_control: bool = False


# ---------------------------------------------------------------------------
# Presence / relay buses
# ---------------------------------------------------------------------------


class InMemorySignalingBus:
    """Shared bus + presence store for running several hubs in one process.

    Used by tests to exercise the multi-worker code path without Redis. The
    API mirrors :class:`RedisSignalingBus`.
    """

    def __init__(self) -> None:
        self._hubs: list["SignalingHub"] = []
        self._watchers: dict[str, dict[str, tuple[str, float]]] = {}
        self._publishers: dict[str, tuple[str, float]] = {}

    def attach(self, hub: "SignalingHub") -> None:
        if hub not in self._hubs:
            self._hubs.append(hub)

    async def publish(self, event: dict[str, Any]) -> None:
        for hub in list(self._hubs):
            await hub.handle_bus_event(event)

    async def watcher_join(self, session_id: str, watcher_id: str, instance_id: str, max_watchers: int, expires_at_ms: float) -> bool:
        now_ms = time.time() * 1000
        session = self._watchers.setdefault(session_id, {})
        for wid, (_, expiry) in list(session.items()):
            if expiry <= now_ms:
                session.pop(wid, None)
        if watcher_id not in session and len(session) >= max_watchers:
            return False
        session[watcher_id] = (instance_id, expires_at_ms)
        return True

    async def watcher_touch(self, session_id: str, watcher_id: str, expires_at_ms: float) -> None:
        session = self._watchers.get(session_id)
        if session and watcher_id in session:
            session[watcher_id] = (session[watcher_id][0], expires_at_ms)

    async def watcher_remove(self, session_id: str, watcher_id: str) -> None:
        session = self._watchers.get(session_id)
        if session:
            session.pop(watcher_id, None)

    async def watcher_instance(self, session_id: str, watcher_id: str) -> str | None:
        self._prune(session_id)
        session = self._watchers.get(session_id) or {}
        entry = session.get(watcher_id)
        return entry[0] if entry else None

    async def watcher_ids(self, session_id: str) -> list[str]:
        self._prune(session_id)
        return list((self._watchers.get(session_id) or {}).keys())

    async def watcher_count(self, session_id: str) -> int:
        self._prune(session_id)
        return len(self._watchers.get(session_id) or {})

    async def publisher_set(self, session_id: str, instance_id: str, ttl_ms: float) -> None:
        self._publishers[session_id] = (instance_id, time.time() * 1000 + ttl_ms)

    async def publisher_touch(self, session_id: str, instance_id: str, ttl_ms: float) -> None:
        entry = self._publishers.get(session_id)
        if entry and entry[0] == instance_id:
            self._publishers[session_id] = (instance_id, time.time() * 1000 + ttl_ms)

    async def publisher_get(self, session_id: str) -> str | None:
        entry = self._publishers.get(session_id)
        if not entry or entry[1] <= time.time() * 1000:
            self._publishers.pop(session_id, None)
            return None
        return entry[0]

    async def publisher_clear(self, session_id: str, instance_id: str) -> None:
        entry = self._publishers.get(session_id)
        if entry and entry[0] == instance_id:
            self._publishers.pop(session_id, None)

    async def clear_session(self, session_id: str) -> None:
        self._watchers.pop(session_id, None)
        self._publishers.pop(session_id, None)

    def _prune(self, session_id: str) -> None:
        now_ms = time.time() * 1000
        session = self._watchers.get(session_id)
        if not session:
            return
        for wid, (_, expiry) in list(session.items()):
            if expiry <= now_ms:
                session.pop(wid, None)
        if not session:
            self._watchers.pop(session_id, None)


class RedisSignalingBus:
    """Redis Pub/Sub + presence backend for multi-worker signaling.

    ``client`` must be an async Redis-compatible client (``redis.asyncio`` or
    ``fakeredis.aioredis`` in tests) with ``decode_responses=True``.
    """

    def __init__(self, client: Any, channel: str = REDIS_SIGNAL_CHANNEL) -> None:
        self.client = client
        self.channel = channel
        self.hub: SignalingHub | None = None
        self._task: asyncio.Task | None = None
        self._pubsub: Any = None
        self._lua_supported = True

    def attach(self, hub: "SignalingHub") -> None:
        self.hub = hub

    async def start(self) -> None:
        if self._task is not None:
            return
        self._task = asyncio.create_task(self._reader())
        # Wait briefly until the pubsub subscription is active so startup does
        # not drop cross-worker events immediately after boot.
        for _ in range(50):
            if self._pubsub is not None and getattr(self._pubsub, "channels", None):
                break
            await asyncio.sleep(0.02)

    async def _reader(self) -> None:
        """Consume pub/sub messages, reconnecting with backoff after Redis drops."""
        while True:
            pubsub = self.client.pubsub()
            self._pubsub = pubsub
            try:
                await pubsub.subscribe(self.channel)
                while True:
                    message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                    if message is None:
                        continue
                    if message.get("type") != "message":
                        continue
                    try:
                        event = json.loads(message["data"])
                    except (ValueError, TypeError, KeyError):
                        continue
                    if self.hub is not None and isinstance(event, dict):
                        await self.hub.handle_bus_event(event)
            except asyncio.CancelledError:
                try:
                    await pubsub.aclose()
                except Exception:
                    pass
                raise
            except Exception:
                # Dropped Redis connection: close this pubsub and reconnect.
                try:
                    await pubsub.aclose()
                except Exception:
                    pass
                await asyncio.sleep(1.0)

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        pubsub, self._pubsub = self._pubsub, None
        if pubsub is not None:
            try:
                await pubsub.unsubscribe(self.channel)
                await pubsub.aclose()
            except Exception:
                pass

    async def publish(self, event: dict[str, Any]) -> None:
        await self.client.publish(self.channel, json.dumps(event, separators=(",", ":")))

    @staticmethod
    def _keys(session_id: str) -> tuple[str, str, str]:
        prefix = f"{REDIS_KEY_PREFIX}:{session_id}"
        return f"{prefix}:watchers", f"{prefix}:watcher_instances", f"{prefix}:publisher"

    async def watcher_join(self, session_id: str, watcher_id: str, instance_id: str, max_watchers: int, expires_at_ms: float) -> bool:
        wkey, ikey, _ = self._keys(session_id)
        now_ms = int(time.time() * 1000)
        ttl_ms = max(1000, int(WATCHER_IDLE_SECONDS * 1000 * 2))
        # Capacity enforcement must be atomic across API workers. Never fall
        # back to separate ZCARD/ZADD commands: concurrent workers could each
        # observe a free slot and exceed max_watchers. If Redis cannot execute
        # the Lua transaction, fail closed and reject the handshake upstream.
        try:
            joined = await self.client.eval(
                _WATCHER_JOIN_SCRIPT, 2, wkey, ikey,
                now_ms, max_watchers, int(expires_at_ms), watcher_id, instance_id, ttl_ms,
            )
        except Exception as exc:
            raise RuntimeError("Atomic Redis watcher admission is unavailable") from exc
        return bool(int(joined))

    async def watcher_touch(self, session_id: str, watcher_id: str, expires_at_ms: float) -> None:
        wkey, ikey, _ = self._keys(session_id)
        ttl_ms = max(1000, int(WATCHER_IDLE_SECONDS * 1000 * 2))
        try:
            await self.client.zadd(wkey, {watcher_id: expires_at_ms}, xx=True)
            await self.client.pexpire(wkey, ttl_ms)
            await self.client.pexpire(ikey, ttl_ms)
        except Exception:
            pass

    async def watcher_remove(self, session_id: str, watcher_id: str) -> None:
        wkey, ikey, _ = self._keys(session_id)
        await self.client.zrem(wkey, watcher_id)
        await self.client.hdel(ikey, watcher_id)

    async def watcher_instance(self, session_id: str, watcher_id: str) -> str | None:
        wkey, ikey, _ = self._keys(session_id)
        await self.client.zremrangebyscore(wkey, "-inf", int(time.time() * 1000))
        value = await self.client.hget(ikey, watcher_id)
        return value if isinstance(value, str) and value else None

    async def watcher_ids(self, session_id: str) -> list[str]:
        wkey, ikey, _ = self._keys(session_id)
        await self.client.zremrangebyscore(wkey, "-inf", int(time.time() * 1000))
        ids = await self.client.zrange(wkey, 0, -1)
        return [item for item in ids if isinstance(item, str)]

    async def watcher_count(self, session_id: str) -> int:
        wkey, _, _ = self._keys(session_id)
        await self.client.zremrangebyscore(wkey, "-inf", int(time.time() * 1000))
        return int(await self.client.zcard(wkey))

    async def publisher_set(self, session_id: str, instance_id: str, ttl_ms: float) -> None:
        _, _, pkey = self._keys(session_id)
        await self.client.set(pkey, instance_id, px=max(1000, int(ttl_ms)))

    async def publisher_touch(self, session_id: str, instance_id: str, ttl_ms: float) -> None:
        _, _, pkey = self._keys(session_id)
        try:
            await self.client.eval(
                _PUBLISHER_TOUCH_SCRIPT, 1, pkey, instance_id,
                max(1000, int(ttl_ms)),
            )
        except Exception:
            # Fail closed: the lease expires naturally if Redis cannot perform
            # the atomic compare-and-refresh operation.
            pass

    async def publisher_get(self, session_id: str) -> str | None:
        _, _, pkey = self._keys(session_id)
        value = await self.client.get(pkey)
        return value if isinstance(value, str) and value else None

    async def publisher_clear(self, session_id: str, instance_id: str) -> None:
        _, _, pkey = self._keys(session_id)
        try:
            await self.client.eval(_PUBLISHER_CLEAR_SCRIPT, 1, pkey, instance_id)
        except Exception:
            # A stale lease is bounded by its TTL; never issue a racy GET/DEL.
            pass

    async def clear_session(self, session_id: str) -> None:
        wkey, ikey, pkey = self._keys(session_id)
        await self.client.delete(wkey, ikey, pkey)


# ---------------------------------------------------------------------------
# Hub
# ---------------------------------------------------------------------------


class SignalingHub:
    """Routes signaling between one publisher and up to N watchers per session.

    When ``bus`` is provided the hub works as one worker of a multi-instance
    deployment; otherwise all state stays in this process.
    """

    def __init__(
        self,
        bus: Any = None,
        instance_id: str | None = None,
        watcher_idle_seconds: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._channels: dict[str, _Channel] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self.bus = bus
        self.instance_id = instance_id or uuid.uuid4().hex
        self._watcher_idle_seconds = WATCHER_IDLE_SECONDS if watcher_idle_seconds is None else watcher_idle_seconds
        self._clock = clock or time.monotonic
        self._control_rate = STREAM_CONTROL_MAX_PER_SEC
        self._control_burst = float(STREAM_CONTROL_BURST)
        if bus is not None:
            bus.attach(self)

    # -- introspection ----------------------------------------------------

    def session_lock(self, session_id: str) -> asyncio.Lock:
        """Per-session lock serializing registration against revoke/close."""
        lock = self._locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[session_id] = lock
        return lock

    def watcher_count(self, session_id: str) -> int:
        """Local watcher count (all watchers in single-process mode)."""
        channel = self._channels.get(session_id)
        return len(channel.watchers) if channel else 0

    async def total_watcher_count(self, session_id: str) -> int:
        if self.bus is not None:
            return int(await self.bus.watcher_count(session_id))
        return self.watcher_count(session_id)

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

    def _idle_seconds(self) -> float:
        return self._watcher_idle_seconds

    def allow_control_message(self, conn: Connection) -> bool:
        """Per-watcher token bucket for touch commands (never closes WS)."""
        now = self._clock()
        elapsed = max(0.0, now - conn.control_last_refill)
        conn.control_last_refill = now
        conn.control_tokens = min(self._control_burst, conn.control_tokens + elapsed * self._control_rate)
        if conn.control_tokens < 1.0:
            return False
        conn.control_tokens -= 1.0
        return True

    # -- bus helpers ------------------------------------------------------

    async def _publish(self, event: dict[str, Any]) -> None:
        if self.bus is None:
            return
        try:
            await self.bus.publish({**event, "origin": self.instance_id})
        except Exception:
            pass

    async def _notify_watcher_left(self, session_id: str, watcher_id: str) -> None:
        channel = self._channels.get(session_id)
        publisher = channel.publisher if channel else None
        if publisher is not None and not publisher.closed:
            await publisher.send("watcher_left", {"watcher_id": watcher_id})
        elif self.bus is not None:
            await self._publish({"event": "watcher_left", "session_id": session_id, "watcher_id": watcher_id})

    async def touch_presence(self, conn: Connection) -> None:
        if self.bus is None:
            return
        now_ms = time.time() * 1000
        try:
            if conn.role == "watcher":
                await self.bus.watcher_touch(conn.session_id, conn.client_id, now_ms + self._idle_seconds() * 1000)
            else:
                await self.bus.publisher_touch(conn.session_id, self.instance_id, self._idle_seconds() * 1000)
        except Exception:
            pass

    # -- registration -----------------------------------------------------

    async def sweep_stale(self, session_id: str | None = None, now: float | None = None) -> int:
        """Close local watcher connections that stopped sending heartbeats."""
        now = self._clock() if now is None else now
        session_ids = [session_id] if session_id is not None else list(self._channels.keys())
        closed = 0
        for sid in session_ids:
            channel = self._channels.get(sid)
            if not channel or not channel.watchers:
                continue
            for watcher_id, conn in list(channel.watchers.items()):
                if now - conn.last_seen <= self._idle_seconds():
                    continue
                channel.watchers.pop(watcher_id, None)
                if self.bus is not None:
                    try:
                        await self.bus.watcher_remove(sid, watcher_id)
                    except Exception:
                        pass
                await conn.send("error", {"code": "heartbeat_timeout", "message": "Heartbeat timeout"})
                await conn.close(CLOSE_HEARTBEAT_TIMEOUT, "heartbeat_timeout")
                await self._notify_watcher_left(sid, watcher_id)
                closed += 1
            self._gc(sid)
        return closed

    async def register_publisher(
        self, session_id: str, ws: Any, allow_control: bool = False
    ) -> tuple[Connection, list[str]]:
        await self.sweep_stale(session_id)
        conn = Connection(
            ws=ws, role="publisher", session_id=session_id, client_id="publisher", last_seen=self._clock()
        )
        channel = self._channel(session_id)
        previous = channel.publisher
        channel.publisher = conn
        channel.allow_control = allow_control
        existing: list[str] = []
        if self.bus is not None:
            await self.bus.publisher_set(session_id, self.instance_id, self._idle_seconds() * 1000)
            existing = [wid for wid in await self.bus.watcher_ids(session_id) if wid not in channel.watchers]
            await self._publish({"event": "publisher_replaced", "session_id": session_id, "new_instance": self.instance_id})
        if previous is not None and previous is not conn:
            await previous.send("error", {"code": "publisher_replaced", "message": "A newer publisher connection took over"})
            await previous.close(CLOSE_PUBLISHER_REPLACED, "publisher_replaced")
        existing.extend(channel.watchers.keys())
        return conn, existing

    async def register_watcher(
        self, session_id: str, watcher_id: str, ws: Any, max_watchers: int, allow_control: bool = False
    ) -> Connection | None:
        # Sweep idle/closed watchers first so they do not hold a slot forever.
        await self.sweep_stale(session_id)
        channel = self._channel(session_id)
        if self.bus is not None:
            expires_at_ms = time.time() * 1000 + self._idle_seconds() * 1000
            joined = await self.bus.watcher_join(session_id, watcher_id, self.instance_id, max_watchers, expires_at_ms)
            if not joined and max_watchers == 1:
                # Single-watcher permanent room: let a phone refresh/reconnect take over immediately
                # instead of blocking behind a stale socket until idle timeout.
                await self.disconnect_watchers(session_id)
                joined = await self.bus.watcher_join(session_id, watcher_id, self.instance_id, max_watchers, expires_at_ms)
            if not joined:
                return None
        else:
            previous_same = channel.watchers.get(watcher_id)
            if previous_same is None and len(channel.watchers) >= max_watchers:
                if max_watchers == 1 and channel.watchers:
                    old_id, old_conn = next(iter(channel.watchers.items()))
                    channel.watchers.pop(old_id, None)
                    await old_conn.send("error", {"code": "watcher_replaced", "message": "A newer watcher connection took over"})
                    await old_conn.close(CLOSE_TOO_MANY_WATCHERS, "watcher_replaced")
                else:
                    return None
            if previous_same is not None:
                await previous_same.send("error", {"code": "watcher_replaced", "message": "A newer watcher connection took over"})
                await previous_same.close(CLOSE_TOO_MANY_WATCHERS, "watcher_replaced")
        conn = Connection(
            ws=ws, role="watcher", session_id=session_id, client_id=watcher_id, last_seen=self._clock(),
            allow_control=allow_control,
        )
        conn.control_tokens = self._control_burst
        conn.control_last_refill = self._clock()
        previous = channel.watchers.get(watcher_id)
        channel.watchers[watcher_id] = conn
        channel.allow_control = allow_control
        if previous is not None and previous is not conn:
            await previous.close(CLOSE_TOO_MANY_WATCHERS, "watcher_replaced")
        await self._announce_watcher_joined(session_id, watcher_id)
        return conn

    async def _announce_watcher_joined(self, session_id: str, watcher_id: str) -> None:
        channel = self._channels.get(session_id)
        publisher = channel.publisher if channel else None
        if publisher is not None and not publisher.closed:
            await publisher.send("watcher_joined", {"watcher_id": watcher_id})
        if self.bus is not None:
            await self._publish({"event": "watcher_joined", "session_id": session_id, "watcher_id": watcher_id})

    async def notify_publisher_joined(self, session_id: str) -> None:
        channel = self._channels.get(session_id)
        if channel:
            for watcher in list(channel.watchers.values()):
                await watcher.send("publisher_joined", {})
        if self.bus is not None:
            await self._publish({"event": "publisher_joined", "session_id": session_id})

    async def set_session_control_allowed(
        self, session_id: str, allowed: bool, broadcast: bool = True
    ) -> None:
        """Apply live mobile-control enable/disable to this session's connections."""
        channel = self._channels.get(session_id)
        if channel is not None:
            channel.allow_control = allowed
            for watcher in list(channel.watchers.values()):
                watcher.allow_control = allowed
                if not watcher.closed:
                    await watcher.send("control_state", {"allow_control": allowed})
        if broadcast and self.bus is not None:
            await self._publish({"event": "control_mode", "session_id": session_id, "allow_control": allowed})

    # -- relay ------------------------------------------------------------

    @staticmethod
    def _publisher_out(message_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        if message_type == "offer":
            sdp = _valid_sdp(payload)
            if sdp is None:
                raise SignalingError("invalid_offer", "offer requires an SDP starting with v=0")
            return {"sdp": sdp}
        if message_type == "ice":
            if "candidate" not in payload or not _valid_candidate(payload.get("candidate")):
                raise SignalingError("invalid_candidate", "ice requires candidate object or null")
            return {"candidate": payload.get("candidate")}
        if message_type == "bye":
            return {}
        if message_type == "set_mode_result":
            mode = payload.get("mode")
            applied = payload.get("applied")
            if not isinstance(mode, str) or mode not in {"video", "voice_only", "text_only"} or not isinstance(applied, bool):
                raise SignalingError("invalid_stream_mode", "set_mode_result requires a supported mode and boolean applied")
            return {"mode": mode, "applied": applied}
        if message_type == "set_viewport_result":
            width = payload.get("width")
            height = payload.get("height")
            applied = payload.get("applied")
            native_viewer_queued = payload.get("native_viewer_queued", False)
            valid = (
                isinstance(width, int) and not isinstance(width, bool)
                and isinstance(height, int) and not isinstance(height, bool)
                and 320 <= width <= 1920 and 180 <= height <= 1920
                and width % 2 == 0 and height % 2 == 0
                and isinstance(applied, bool)
                and isinstance(native_viewer_queued, bool)
            )
            if not valid:
                raise SignalingError("invalid_viewport", "set_viewport_result requires even bounded dimensions and boolean applied flags")
            return {
                "width": width, "height": height, "applied": applied,
                "native_viewer_queued": native_viewer_queued,
            }
        if message_type == "control_event":
            event_type = payload.get("event_type")
            data = payload.get("data")
            if event_type not in MOBILE_CONTROL_EVENTS or not isinstance(data, dict):
                raise SignalingError("invalid_control_event", "control_event requires an allowed event_type and object data")
            try:
                encoded = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            except (TypeError, ValueError):
                raise SignalingError("invalid_control_event", "control_event data must be JSON serializable")
            if len(encoded.encode("utf-8")) > 8192:
                raise SignalingError("message_too_large", "control_event data exceeds 8 KiB")
            return {"event_type": event_type, "data": data}
        # set_quality_result
        preset = payload.get("preset")
        applied = payload.get("applied")
        if preset not in QUALITY_PRESETS or not isinstance(applied, bool):
            raise SignalingError("invalid_quality", "set_quality_result requires preset and boolean applied")
        return {"preset": preset, "applied": applied}

    @staticmethod
    def _validate_control(payload: dict[str, Any]) -> tuple[str, dict[str, Any], int | None]:
        """Validate mobile control command type, numeric ranges and text bounds.

        Returns (command, sanitized_args, seq). Unknown fields are dropped and
        every Creator/authoring action type is rejected by the strict allowlist.
        """
        command = payload.get("command")
        args = payload.get("args", {})
        if not isinstance(command, str) or command not in MOBILE_CONTROL_COMMANDS or not isinstance(args, dict):
            raise SignalingError("control_type_denied", "Unsupported mobile control command")

        def num(name: str, low: float, high: float) -> float:
            value = args.get(name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise SignalingError("invalid_control", f"{command}.{name} must be a finite number")
            if not (low <= value <= high):
                raise SignalingError("invalid_control", f"{command}.{name} must be within [{low}, {high}]")
            return float(value)

        def flag(name: str) -> bool:
            value = args.get(name)
            if not isinstance(value, bool):
                raise SignalingError("invalid_control", f"{command}.{name} must be boolean")
            return value

        clean: dict[str, Any]
        if command == "move":
            clean = {"x": num("x", -1.0, 1.0), "y": num("y", -1.0, 1.0),
                     "run": flag("run"), "fly": flag("fly"), "stand_up": flag("stand_up")}
        elif command == "camera":
            clean = {"delta_yaw": num("delta_yaw", -1.0, 1.0), "delta_pitch": num("delta_pitch", -1.0, 1.0),
                     "delta_zoom": num("delta_zoom", -5.0, 5.0), "toggle_mouselook": flag("toggle_mouselook")}
        elif command == "tap_pick":
            clean = {"u": num("u", 0.0, 1.0), "v": num("v", 0.0, 1.0)}
        elif command == "object_action":
            object_id = args.get("object_id")
            action = args.get("action")
            if not isinstance(object_id, str) or not _SAFE_ID_RE.match(object_id):
                raise SignalingError("invalid_control", "object_id is invalid")
            if action not in MOBILE_OBJECT_ACTIONS:
                raise SignalingError("control_action_denied", "Object action is not allowed from mobile control")
            clean = {"object_id": object_id, "action": action}
        elif command == "send_chat":
            text = args.get("text")
            channel = args.get("channel", "")
            target_id = args.get("target_id", "")
            if not isinstance(text, str) or not (1 <= len(text) <= 1024) or len(text.encode("utf-8")) > 4096:
                raise SignalingError("invalid_control", "chat text length invalid")
            if not text.strip() or any(ch in text for ch in ("\x00", "\r", "\n")):
                raise SignalingError("invalid_control", "chat text contains forbidden control characters")
            if not isinstance(channel, str) or (channel not in ("", "local", "im") and not _CHAT_CHANNEL_RE.match(channel)):
                raise SignalingError("invalid_control", "chat channel invalid")
            if not isinstance(target_id, str) or (target_id != "" and not _SAFE_ID_RE.match(target_id)):
                raise SignalingError("invalid_control", "chat target_id invalid")
            clean = {"channel": channel, "target_id": target_id, "text": text}
        elif command == "request_friends":
            clean = {}
        else:
            raise SignalingError("control_type_denied", "Unsupported mobile control command")

        seq = payload.get("seq")
        if seq is not None and (isinstance(seq, bool) or not isinstance(seq, int) or not (0 <= seq <= 2**31 - 1)):
            raise SignalingError("invalid_control", "seq must be a non-negative integer")
        return command, clean, seq

    @staticmethod
    def _watcher_out(message_type: str, client_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        if message_type == "answer":
            sdp = _valid_sdp(payload)
            if sdp is None:
                raise SignalingError("invalid_answer", "answer requires an SDP starting with v=0")
            return {"from": client_id, "sdp": sdp}
        if message_type == "ice":
            if "candidate" not in payload or not _valid_candidate(payload.get("candidate")):
                raise SignalingError("invalid_candidate", "ice requires candidate object or null")
            return {"from": client_id, "candidate": payload.get("candidate")}
        if message_type == "set_quality":
            preset = payload.get("preset")
            if preset not in QUALITY_PRESETS:
                raise SignalingError("invalid_quality", "set_quality preset is not supported")
            return {"from": client_id, "preset": preset}
        if message_type == "set_mode":
            mode = payload.get("mode")
            if not isinstance(mode, str) or mode not in {"video", "voice_only", "text_only"}:
                raise SignalingError("invalid_stream_mode", "set_mode requires video, voice_only, or text_only")
            return {"from": client_id, "mode": mode}
        if message_type == "set_viewport":
            width = payload.get("width")
            height = payload.get("height")
            valid = (
                isinstance(width, int) and not isinstance(width, bool)
                and isinstance(height, int) and not isinstance(height, bool)
                and 320 <= width <= 1920 and 180 <= height <= 1920
                and width % 2 == 0 and height % 2 == 0
            )
            if not valid:
                raise SignalingError("invalid_viewport", "set_viewport requires even width/height within supported bounds")
            return {"from": client_id, "width": width, "height": height}
        if message_type == "control":
            command, clean, seq = SignalingHub._validate_control(payload)
            out: dict[str, Any] = {"from": client_id, "command": command, "args": clean}
            if seq is not None:
                out["seq"] = seq
            return out
        return {"from": client_id}  # bye

    async def relay_from_publisher(self, conn: Connection, message_type: str, payload: dict[str, Any]) -> None:
        channel = self._channels.get(conn.session_id)
        if not channel or channel.publisher is not conn:
            await conn.send("error", {"code": "not_publisher", "message": "Connection is not the active publisher"})
            return
        if message_type not in PUBLISHER_RELAY_TYPES:
            raise SignalingError("unknown_message_type", f"Publisher cannot send '{message_type}'")
        if message_type == "control_event" and not payload.get("to"):
            out = self._publisher_out(message_type, payload)
            for watcher in list(channel.watchers.values()):
                if not watcher.closed:
                    await watcher.send(message_type, out)
            await self._publish({
                "event": "broadcast_to_watchers", "session_id": conn.session_id,
                "type": message_type, "payload": out,
            })
            return
        target_id = _watcher_target(payload)
        target = channel.watchers.get(target_id)
        target_instance: str | None = None
        if target is None or target.closed:
            target = None
            target_instance = await self.bus.watcher_instance(conn.session_id, target_id) if self.bus is not None else None
            if target_instance is None:
                await conn.send("error", {"code": "unknown_watcher", "message": "Watcher is not connected to this session"})
                return
        out = self._publisher_out(message_type, payload)
        if target is not None:
            await target.send(message_type, out)
            return
        await self._publish({
            "event": "to_watcher", "session_id": conn.session_id,
            "instance": target_instance, "watcher_id": target_id,
            "type": message_type, "payload": out,
        })

    async def relay_from_watcher(self, conn: Connection, message_type: str, payload: dict[str, Any]) -> None:
        channel = self._channels.get(conn.session_id)
        if not channel or channel.watchers.get(conn.client_id) is not conn:
            await conn.send("error", {"code": "not_watcher", "message": "Watcher is no longer attached"})
            return
        if message_type not in WATCHER_RELAY_TYPES:
            raise SignalingError("unknown_message_type", f"Watcher cannot send '{message_type}'")
        if message_type == "control":
            command, _, _ = self._validate_control(payload)
            # Nearby text chat is a communication feature, not avatar movement
            # control. Keep it available when touch/gameplay control is disabled.
            if command not in MOBILE_CHAT_COMMANDS and (not conn.allow_control or not channel.allow_control):
                raise SignalingError("control_disabled", "Mobile control is disabled for this session")
            if not self.allow_control_message(conn):
                raise SignalingError("control_rate_limited", "Mobile control rate limit exceeded")
        publisher = channel.publisher
        if publisher is None or publisher.closed:
            publisher = None
            target_instance = await self.bus.publisher_get(conn.session_id) if self.bus is not None else None
            if target_instance is None:
                await conn.send("error", {"code": "publisher_unavailable", "message": "Publisher is not connected"})
                return
        else:
            target_instance = None
        out = self._watcher_out(message_type, conn.client_id, payload)
        if publisher is not None:
            await publisher.send(message_type, out)
            return
        await self._publish({
            "event": "to_publisher", "session_id": conn.session_id,
            "instance": target_instance, "type": message_type, "payload": out,
        })

    # -- unregister / teardown -------------------------------------------

    async def unregister(self, conn: Connection) -> None:
        channel = self._channels.get(conn.session_id)
        conn.closed = True
        if channel is None:
            return
        if conn.role == "publisher" and channel.publisher is conn:
            channel.publisher = None
            if self.bus is not None:
                await self.bus.publisher_clear(conn.session_id, self.instance_id)
                await self._publish({"event": "publisher_left", "session_id": conn.session_id})
            for watcher in list(channel.watchers.values()):
                await watcher.send("publisher_left", {})
        elif conn.role == "watcher" and channel.watchers.get(conn.client_id) is conn:
            channel.watchers.pop(conn.client_id, None)
            if self.bus is not None:
                try:
                    await self.bus.watcher_remove(conn.session_id, conn.client_id)
                except Exception:
                    pass
            await self._notify_watcher_left(conn.session_id, conn.client_id)
        self._gc(conn.session_id)

    async def disconnect_watchers(self, session_id: str, reason: str = "revoked", broadcast: bool = True) -> None:
        """Revoke every watcher of the session on every worker (keeps publisher)."""
        channel = self._channels.get(session_id)
        watchers = list(channel.watchers.values()) if channel else []
        if channel:
            channel.watchers.clear()
        for watcher in watchers:
            if self.bus is not None:
                try:
                    await self.bus.watcher_remove(session_id, watcher.client_id)
                except Exception:
                    pass
            await watcher.send("viewers_revoked", {"reason": reason})
            await watcher.close(CLOSE_UNAUTHORIZED, "viewers_revoked")
            await self._notify_watcher_left(session_id, watcher.client_id)
        if self.bus is not None and broadcast:
            await self._publish({"event": "revoke", "session_id": session_id, "reason": reason})

    async def end_session(self, session_id: str, reason: str = "closed", broadcast: bool = True) -> None:
        """End the session locally and notify every worker."""
        channel = self._channels.pop(session_id, None)
        if channel is not None:
            if channel.publisher is not None:
                await channel.publisher.send("session_ended", {"reason": reason})
                await channel.publisher.close(CLOSE_SESSION_ENDED, "session_ended")
            for watcher in list(channel.watchers.values()):
                await watcher.send("session_ended", {"reason": reason})
                await watcher.close(CLOSE_SESSION_ENDED, "session_ended")
            channel.watchers.clear()
        if self.bus is not None:
            try:
                await self.bus.clear_session(session_id)
            except Exception:
                pass
            if broadcast:
                await self._publish({"event": "session_ended", "session_id": session_id, "reason": reason})

    # -- incoming bus events ---------------------------------------------

    async def handle_bus_event(self, event: dict[str, Any]) -> None:
        if not isinstance(event, dict) or event.get("origin") == self.instance_id:
            return
        kind = event.get("event")
        session_id = event.get("session_id")
        if not isinstance(session_id, str):
            return
        channel = self._channels.get(session_id)
        if kind == "watcher_joined":
            if channel and channel.publisher and not channel.publisher.closed:
                await channel.publisher.send("watcher_joined", {"watcher_id": event.get("watcher_id")})
        elif kind == "watcher_left":
            if channel and channel.publisher and not channel.publisher.closed:
                await channel.publisher.send("watcher_left", {"watcher_id": event.get("watcher_id")})
        elif kind == "publisher_joined":
            if channel:
                for watcher in list(channel.watchers.values()):
                    await watcher.send("publisher_joined", {})
        elif kind == "publisher_left":
            if channel:
                for watcher in list(channel.watchers.values()):
                    await watcher.send("publisher_left", {})
        elif kind == "publisher_replaced":
            if channel and channel.publisher and event.get("new_instance") != self.instance_id:
                old, channel.publisher = channel.publisher, None
                await old.send("error", {"code": "publisher_replaced", "message": "A newer publisher connection took over"})
                await old.close(CLOSE_PUBLISHER_REPLACED, "publisher_replaced")
                self._gc(session_id)
        elif kind == "to_watcher":
            if event.get("instance") != self.instance_id or not channel:
                return
            target = channel.watchers.get(str(event.get("watcher_id", "")))
            if target is not None and not target.closed:
                await target.send(str(event.get("type", "")), event.get("payload") or {})
        elif kind == "broadcast_to_watchers":
            if not channel:
                return
            for target in list(channel.watchers.values()):
                if not target.closed:
                    await target.send(str(event.get("type", "")), event.get("payload") or {})
        elif kind == "to_publisher":
            if event.get("instance") != self.instance_id or not channel:
                return
            if channel.publisher and not channel.publisher.closed:
                await channel.publisher.send(str(event.get("type", "")), event.get("payload") or {})
        elif kind == "revoke":
            await self.disconnect_watchers(session_id, str(event.get("reason", "revoked")), broadcast=False)
        elif kind == "session_ended":
            await self.end_session(session_id, str(event.get("reason", "closed")), broadcast=False)
        elif kind == "control_mode":
            await self.set_session_control_allowed(session_id, bool(event.get("allow_control", False)), broadcast=False)


def build_default_hub() -> SignalingHub:
    """Create the process hub, using Redis when configured for multi-worker mode."""
    if not REDIS_URL:
        return SignalingHub()
    import redis.asyncio as aioredis

    client = aioredis.from_url(REDIS_URL, decode_responses=True)
    bus = RedisSignalingBus(client)
    hub = SignalingHub(bus=bus)
    hub._redis_client = client  # keep a handle for shutdown  # type: ignore[attr-defined]
    return hub


# Process-wide singleton used by the stream router.
signaling_hub = build_default_hub()


async def start_signaling_hub(hub: SignalingHub | None = None) -> None:
    target = hub or signaling_hub
    if target.bus is not None and hasattr(target.bus, "start"):
        await target.bus.start()


async def stop_signaling_hub(hub: SignalingHub | None = None) -> None:
    target = hub or signaling_hub
    if target.bus is not None and hasattr(target.bus, "stop"):
        await target.bus.stop()
    client = getattr(target, "_redis_client", None)
    if client is not None:
        try:
            await client.aclose()
        except Exception:
            pass