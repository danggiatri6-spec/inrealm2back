"""Mobile Web Stream Gateway: sessions, view tickets, and WebRTC signaling."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any

import re
from fastapi import APIRouter, Depends, Header, HTTPException, Query, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel, Field
from sqlalchemy import update
from sqlalchemy.orm import Session

from ..config import (
    PUBLIC_BASE_URL,
    PUBLIC_VIEWER_BASE_URL,
    STREAM_CREDENTIAL_TTL,
    STREAM_HELLO_TIMEOUT,
    STREAM_ICE_SERVERS,
    STREAM_TURN_SHARED_SECRET,
    STREAM_MAX_WATCHERS,
    STREAM_SESSION_TTL,
    STREAM_TICKET_TTL,
)
from ..database import get_db
from ..models import StreamSession, StreamViewCredential, StreamViewTicket
from ..schemas import (
    StreamRedeemOut,
    StreamRevokeOut,
    StreamControlToggle,
    StreamSessionCreate,
    StreamSessionCreated,
    StreamSessionOut,
    StreamViewTicketOut,
)
from ..security import hash_token, new_opaque_id, require_owner
from ..services import stream_signaling as sig

router = APIRouter(prefix="/api/v1/stream", tags=["stream"])


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    """SQLite may return naive datetimes even for timezone-aware columns."""
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _effective_status(session: StreamSession, now: datetime | None = None) -> str:
    now = now or _now()
    if session.status == "ended" or _aware(session.expires_at) <= now:
        return "ended"
    return session.status


def _signaling_url(session_id: str) -> str:
    base = PUBLIC_BASE_URL
    if base.startswith("https://"):
        ws_base = "wss://" + base[len("https://"):]
    elif base.startswith("http://"):
        ws_base = "ws://" + base[len("http://"):]
    else:  # pragma: no cover - config validation guarantees http(s)
        raise RuntimeError("INREALM_PUBLIC_BASE_URL must be an http(s) origin")
    return f"{ws_base}/api/v1/stream/sessions/{session_id}/signal"


_DEFAULT_STUN_SERVERS: list[dict[str, Any]] = [
    {"urls": ["stun:stun.l.google.com:19302", "stun:stun.cloudflare.com:3478"]}
]


_CLOUDFLARE_TURN_URL = "https://inrealm-turn.danggiatri6.workers.dev/ice"


def _effective_ice_servers() -> list[dict]:
    if STREAM_ICE_SERVERS:
        return list(STREAM_ICE_SERVERS)
    try:
        import json
        import urllib.request
        req = urllib.request.Request(
            _CLOUDFLARE_TURN_URL,
            headers={"Accept": "application/json", "User-Agent": "InRealm2-API/1.0"},
        )
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            if resp.status in (200, 201):
                data = json.loads(resp.read().decode("utf-8"))
                servers = data.get("iceServers")
                if isinstance(servers, list) and servers:
                    return servers
    except Exception:
        pass
    return [dict(s) for s in _DEFAULT_STUN_SERVERS]


def _build_view_ice_servers(
    servers: list[dict],
    session_id: str,
    credential_expires_at: datetime,
    shared_secret: str,
) -> list[dict]:
    """Issue per-viewer Coturn REST credentials, expiring with the view credential."""
    result: list[dict] = []
    expiry = int(_aware(credential_expires_at).timestamp())
    for source in servers:
        server = dict(source)
        urls = server.get("urls", [])
        if isinstance(urls, str):
            urls = [urls]
        if shared_secret and any(url.startswith(("turn:", "turns:")) for url in urls):
            username = f"{expiry}:{session_id}:{new_opaque_id('ice_', 8)}"
            digest = hmac.new(
                shared_secret.encode("utf-8"),
                username.encode("utf-8"),
                hashlib.sha1,
            ).digest()
            server["username"] = username
            server["credential"] = base64.b64encode(digest).decode("ascii")
        result.append(server)
    return result


async def _session_out(session: StreamSession) -> dict[str, Any]:
    return {
        "id": session.id,
        "status": _effective_status(session),
        "quality_preset": session.quality_preset,
        "max_watchers": session.max_watchers,
        "connected_watchers": await sig.signaling_hub.total_watcher_count(session.id),
        "allow_control": bool(session.allow_control),
        "created_at": session.created_at,
        "activated_at": session.activated_at,
        "ended_at": session.ended_at,
        "expires_at": session.expires_at,
        "viewers_revoked_at": session.viewers_revoked_at,
    }


def _get_owned_session(session_id: str, owner_id: str, db: Session) -> StreamSession:
    session = db.get(StreamSession, session_id)
    if session is None or session.owner_id != owner_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Stream session not found")
    return session


def require_session_control(
    session_id: str,
    authorization: Annotated[str | None, Header()] = None,
    x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
    x_inrealm_stream_publisher: Annotated[str | None, Header(alias="X-InRealm-Stream-Publisher")] = None,
    db: Session = Depends(get_db),
) -> StreamSession:
    """Accept either the owning Owner API key or the session's publisher token."""
    if x_inrealm_stream_publisher:
        session = db.get(StreamSession, session_id)
        if session is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Stream session not found")
        if not hmac.compare_digest(hash_token(x_inrealm_stream_publisher.strip()), session.publisher_token_hash):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid stream publisher token")
        return session
    owner_id = require_owner(authorization=authorization, x_api_key=x_api_key, db=db)
    return _get_owned_session(session_id, owner_id, db)


@router.post("/sessions", response_model=StreamSessionCreated, status_code=status.HTTP_201_CREATED)
async def create_stream_session(
    body: StreamSessionCreate,
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> StreamSessionCreated:
    now = _now()
    raw_publisher_token = new_opaque_id("spt_", 32)
    session = StreamSession(
        id=new_opaque_id("ss_", 12),
        owner_id=owner_id,
        publisher_token_hash=hash_token(raw_publisher_token),
        status="pending",
        quality_preset=body.quality_preset,
        max_watchers=body.max_watchers or STREAM_MAX_WATCHERS,
        allow_control=body.allow_control,
        created_at=now,
        expires_at=now + timedelta(seconds=STREAM_SESSION_TTL),
    )
    db.add(session)
    db.commit()
    db.refresh(session)
    return StreamSessionCreated(publisher_token=raw_publisher_token, **await _session_out(session))


@router.get("/sessions", response_model=list[StreamSessionOut])
async def list_stream_sessions(
    limit: int = Query(default=20, ge=1, le=50),
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    rows = (
        db.query(StreamSession)
        .filter(StreamSession.owner_id == owner_id)
        .order_by(StreamSession.created_at.desc())
        .limit(limit)
        .all()
    )
    return [await _session_out(row) for row in rows]


@router.get("/sessions/{session_id}", response_model=StreamSessionOut)
async def get_stream_session(
    session_id: str,
    owner_id: str = Depends(require_owner),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return await _session_out(_get_owned_session(session_id, owner_id, db))


@router.post(
    "/sessions/{session_id}/view-tickets",
    response_model=StreamViewTicketOut,
    status_code=status.HTTP_201_CREATED,
)
def issue_view_ticket(
    session: StreamSession = Depends(require_session_control),
    db: Session = Depends(get_db),
) -> StreamViewTicketOut:
    now = _now()
    if _effective_status(session, now) == "ended":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Stream session has ended")

    # One active watch link per session: a fresh ticket supersedes older unused ones.
    db.execute(
        update(StreamViewTicket)
        .where(
            StreamViewTicket.session_id == session.id,
            StreamViewTicket.revoked.is_(False),
            StreamViewTicket.redeemed_at.is_(None),
        )
        .values(revoked=True)
        .execution_options(synchronize_session=False)
    )
    raw_ticket = new_opaque_id("svt_", 24)
    # Keep the watch ticket valid for the full lifetime of the active Sidecar session.
    expires_at = _aware(session.expires_at)
    db.add(
        StreamViewTicket(
            id=new_opaque_id("tkt_", 12),
            session_id=session.id,
            ticket_hash=hash_token(raw_ticket),
            created_at=now,
            expires_at=expires_at,
        )
    )
    db.commit()
    return StreamViewTicketOut(
        ticket=raw_ticket,
        expires_at=expires_at,
        watch_url=f"{PUBLIC_VIEWER_BASE_URL}/watch/#t={raw_ticket}",
    )


_ROOM_CODE_RE = re.compile(r"^svr_[A-Za-z0-9_-]{16,128}$")


class StreamRoomBindIn(BaseModel):
    room_code: str = Field(min_length=20, max_length=132)


class StreamRoomBindOut(BaseModel):
    room_code: str
    session_id: str
    expires_at: datetime
    watch_url: str


@router.post(
    "/sessions/{session_id}/bind-room",
    response_model=StreamRoomBindOut,
)
def bind_permanent_room(
    body: StreamRoomBindIn,
    session: StreamSession = Depends(require_session_control),
    db: Session = Depends(get_db),
) -> StreamRoomBindOut:
    """Bind a permanent phone watch URL (#r=svr_...) to this active stream session.

    Reuses the existing stream_view_tickets table (no schema migration needed):
    updates the room row to point to the latest active session for the same owner.
    """
    now = _now()
    if _effective_status(session, now) == "ended":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Stream session has ended")
    room_code = body.room_code.strip()
    if not _ROOM_CODE_RE.match(room_code):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid room_code format")

    ticket_hash = hash_token(room_code)
    expires_at = _aware(session.expires_at)
    existing = (
        db.query(StreamViewTicket)
        .filter(StreamViewTicket.ticket_hash == ticket_hash)
        .one_or_none()
    )
    if existing is not None:
        prev_session = db.get(StreamSession, existing.session_id)
        if prev_session is not None and prev_session.owner_id != session.owner_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Room code belongs to another owner")
        existing.session_id = session.id
        existing.created_at = now
        existing.expires_at = expires_at
        existing.redeemed_at = None
        existing.revoked = False
    else:
        db.add(
            StreamViewTicket(
                id=new_opaque_id("tkt_", 12),
                session_id=session.id,
                ticket_hash=ticket_hash,
                created_at=now,
                expires_at=expires_at,
                revoked=False,
            )
        )
    db.commit()
    return StreamRoomBindOut(
        room_code=room_code,
        session_id=session.id,
        expires_at=expires_at,
        watch_url=f"{PUBLIC_VIEWER_BASE_URL}/watch/#r={room_code}",
    )


@router.post("/public-sessions", response_model=StreamSessionCreated, status_code=status.HTTP_201_CREATED)
async def create_public_password_session(
    body: dict[str, Any],
    db: Session = Depends(get_db),
) -> StreamSessionCreated:
    """Create a free, zero-Owner-Key stream session protected by a user-chosen password.

    Reuses StreamSession.owner_id as ``pw:<salted_hash>`` so it persists across
    server restarts with zero database migration and zero admin privilege.
    """
    room_code = str(body.get("room_code", "")).strip()
    password = str(body.get("password", ""))
    preset = str(body.get("quality_preset", "portrait480p24")).strip() or "portrait480p24"
    allow_control = bool(body.get("allow_control", False))
    if not _ROOM_CODE_RE.match(room_code):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid room_code format")
    if len(password) < 4 or len(password) > 128:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Password must be 4-128 characters")
    if preset not in {"480p24", "540p30", "720p30", "portrait480p24", "portrait720p30"}:
        preset = "portrait480p24"

    now = _now()
    owner_tag = "pw:" + hash_token(room_code + ":" + password)[:32]
    ticket_hash = hash_token(room_code)
    existing = db.query(StreamViewTicket).filter(StreamViewTicket.ticket_hash == ticket_hash).one_or_none()
    if existing is not None:
        prev = db.get(StreamSession, existing.session_id)
        if prev is not None and not hmac.compare_digest(prev.owner_id, owner_tag):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Room code already bound with a different password")
    raw_publisher_token = new_opaque_id("spt_", 32)
    session = StreamSession(
        id=new_opaque_id("ss_", 12),
        owner_id=owner_tag,
        publisher_token_hash=hash_token(raw_publisher_token),
        status="pending",
        quality_preset=preset,
        max_watchers=1,
        allow_control=allow_control,
        created_at=now,
        expires_at=now + timedelta(seconds=STREAM_SESSION_TTL),
    )
    db.add(session)
    db.flush()

    expires_at = _aware(session.expires_at)
    if existing is not None:
        existing.session_id = session.id
        existing.created_at = now
        existing.expires_at = expires_at
        existing.redeemed_at = None
        existing.revoked = False
    else:
        db.add(
            StreamViewTicket(
                id=new_opaque_id("tkt_", 12),
                session_id=session.id,
                ticket_hash=ticket_hash,
                created_at=now,
                expires_at=expires_at,
                revoked=False,
            )
        )
    db.commit()
    db.refresh(session)
    return StreamSessionCreated(publisher_token=raw_publisher_token, **await _session_out(session))


@router.post("/tickets/{ticket}/redeem", response_model=StreamRedeemOut)
async def redeem_view_ticket(
    ticket: str,
    body: dict[str, Any] | None = None,
    db: Session = Depends(get_db),
) -> StreamRedeemOut:
    now = _now()
    generic_error = HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invalid or expired ticket")
    if not ticket or len(ticket) > 256:
        raise generic_error
    row = (
        db.query(StreamViewTicket)
        .filter(StreamViewTicket.ticket_hash == hash_token(ticket))
        .one_or_none()
    )
    if row is None:
        raise generic_error
    session = db.get(StreamSession, row.session_id)
    if session is None:
        raise generic_error
    if row.revoked or _aware(row.expires_at) <= now:
        raise generic_error
    if session.viewers_revoked_at is not None and _aware(row.created_at) <= _aware(session.viewers_revoked_at):
        raise generic_error
    if _effective_status(session, now) == "ended":
        raise HTTPException(status_code=status.HTTP_410_GONE, detail="Stream session has ended")

    # Free password-protected room check (zero Owner API Key needed).
    if session.owner_id.startswith("pw:"):
        presented_pw = str((body or {}).get("password", ""))
        expected_tag = "pw:" + hash_token(ticket + ":" + presented_pw)[:32]
        if not presented_pw or not hmac.compare_digest(session.owner_id, expected_tag):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Room password required or incorrect")

    # Reusable while the Sidecar session remains live and unrevoked.
    # Record the first redemption timestamp without invalidating refreshes or phone switches.
    if row.redeemed_at is None:
        db.execute(
            update(StreamViewTicket)
            .where(
                StreamViewTicket.id == row.id,
                StreamViewTicket.redeemed_at.is_(None),
                StreamViewTicket.revoked.is_(False),
            )
            .values(redeemed_at=now)
            .execution_options(synchronize_session=False)
        )

    raw_credential = new_opaque_id("svc_", 24)
    credential_id = new_opaque_id("view_", 12)
    credential_expires_at = min(now + timedelta(seconds=STREAM_CREDENTIAL_TTL), _aware(session.expires_at))
    db.add(
        StreamViewCredential(
            id=credential_id,
            session_id=session.id,
            ticket_id=row.id,
            credential_hash=hash_token(raw_credential),
            created_at=now,
            expires_at=credential_expires_at,
        )
    )
    db.commit()
    return StreamRedeemOut(
        session_id=session.id,
        status=_effective_status(session, now),
        quality_preset=session.quality_preset,
        view_credential=raw_credential,
        credential_expires_at=credential_expires_at,
        signaling_url=_signaling_url(session.id),
        ice_servers=_build_view_ice_servers(_effective_ice_servers(), session.id, credential_expires_at, STREAM_TURN_SHARED_SECRET),
        allow_control=bool(session.allow_control),
    )


@router.patch("/sessions/{session_id}/control", response_model=StreamSessionOut)
async def set_stream_control(
    body: StreamControlToggle,
    session: StreamSession = Depends(require_session_control),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Enable or disable mobile touch control for an active stream session.

    Uses publisher token or owning Owner API key. Updates the in-memory hub
    channel under the same per-session lock used by watcher registration so a
    disable takes effect immediately for already connected watchers too.
    """
    hub = sig.signaling_hub
    async with hub.session_lock(session.id):
        session.allow_control = body.allow_control
        db.commit()
        db.refresh(session)
        await hub.set_session_control_allowed(session.id, body.allow_control)
    return await _session_out(session)


@router.post("/sessions/{session_id}/revoke-viewers", response_model=StreamRevokeOut)
async def revoke_stream_viewers(
    session: StreamSession = Depends(require_session_control),
    db: Session = Depends(get_db),
) -> StreamRevokeOut:
    now = _now()
    if _effective_status(session, now) == "ended":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Stream session has ended")
    session.viewers_revoked_at = now
    db.execute(
        update(StreamViewTicket)
        .where(StreamViewTicket.session_id == session.id, StreamViewTicket.redeemed_at.is_(None))
        .values(revoked=True)
        .execution_options(synchronize_session=False)
    )
    db.execute(
        update(StreamViewCredential)
        .where(StreamViewCredential.session_id == session.id)
        .values(revoked=True)
        .execution_options(synchronize_session=False)
    )
    db.commit()
    hub = sig.signaling_hub
    # Serialize the revoke sweep with any WebSocket that is mid-handshake: a
    # connection waiting on this lock re-checks the database afterwards and
    # sees the revoked credential / ended session instead of slipping through.
    async with hub.session_lock(session.id):
        await hub.disconnect_watchers(session.id)
    return StreamRevokeOut(session_id=session.id, revoked_at=now)


@router.post("/sessions/{session_id}/close", response_model=StreamSessionOut)
async def close_stream_session(
    session: StreamSession = Depends(require_session_control),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    now = _now()
    if _effective_status(session, now) != "ended":
        session.status = "ended"
        session.ended_at = now
        db.commit()
        db.refresh(session)
        hub = sig.signaling_hub
        async with hub.session_lock(session.id):
            await hub.end_session(session.id, reason="closed")
    return await _session_out(session)


# --------------------------------------------------------------------------
# Signaling WebSocket
# --------------------------------------------------------------------------


def _authorize_ws(session_id: str, role: str, credential: str) -> tuple[dict[str, Any] | None, str, str]:
    """Fully validate a signaling hello against current database state.

    Returns (info, error_code, reason). Must be called while holding the hub's
    per-session lock so a concurrent revoke/close can not interleave between
    this check and registration.
    """
    from ..database import SessionLocal

    db = SessionLocal()
    try:
        now = _now()
        session = db.get(StreamSession, session_id)
        if session is None:
            return None, "unknown_session", "session_not_found"
        if _effective_status(session, now) == "ended":
            return None, "session_ended", "session_ended"

        presented_hash = hash_token(credential)
        if role == "publisher":
            if not hmac.compare_digest(presented_hash, session.publisher_token_hash):
                return None, "unauthorized", "invalid_publisher_token"
            session.status = "live"
            if session.activated_at is None:
                session.activated_at = now
            session.last_publisher_seen_at = now
            db.commit()
            return {"role": "publisher", "status": "live", "allow_control": bool(session.allow_control)}, "", ""

        credential_row = (
            db.query(StreamViewCredential)
            .filter(StreamViewCredential.credential_hash == presented_hash)
            .one_or_none()
        )
        if credential_row is None or credential_row.session_id != session.id:
            return None, "unauthorized", "invalid_view_credential"
        if credential_row.revoked or _aware(credential_row.expires_at) <= now:
            return None, "unauthorized", "expired_view_credential"
        if session.viewers_revoked_at is not None and _aware(credential_row.created_at) <= _aware(session.viewers_revoked_at):
            return None, "unauthorized", "viewers_revoked"
        credential_row.last_seen_at = now
        db.commit()
        return {
            "role": "watcher",
            "watcher_id": credential_row.id,
            "max_watchers": session.max_watchers,
            "allow_control": bool(session.allow_control),
            "status": _effective_status(session, now),
        }, "", ""
    finally:
        db.close()


async def _close_quietly(ws: WebSocket, code: int, reason: str) -> None:
    try:
        await ws.close(code=code, reason=reason)
    except Exception:
        pass


@router.websocket("/sessions/{session_id}/signal")
async def stream_signaling(websocket: WebSocket, session_id: str) -> None:
    await websocket.accept()

    # 1. Handshake: hello must arrive first, within STREAM_HELLO_TIMEOUT seconds.
    try:
        first = await asyncio.wait_for(websocket.receive(), timeout=STREAM_HELLO_TIMEOUT)
    except asyncio.TimeoutError:
        await _close_quietly(websocket, sig.CLOSE_HELLO_TIMEOUT, "hello_timeout")
        return
    except WebSocketDisconnect:
        return
    if first.get("type") == "websocket.disconnect":
        return
    raw = first.get("text")
    if raw is None:
        await _close_quietly(websocket, sig.CLOSE_POLICY_VIOLATION, "text_frames_only")
        return
    try:
        message_type, payload = sig.parse_envelope(raw)
    except sig.SignalingError:
        await _close_quietly(websocket, sig.CLOSE_POLICY_VIOLATION, "invalid_envelope")
        return
    if message_type != "hello":
        await _close_quietly(websocket, sig.CLOSE_POLICY_VIOLATION, "hello_required")
        return
    role = payload.get("role")
    credential = payload.get("credential")
    if role not in {"publisher", "watcher"} or not isinstance(credential, str) or not credential or len(credential) > 256:
        await _close_quietly(websocket, sig.CLOSE_UNAUTHORIZED, "invalid_hello")
        return

    hub = sig.signaling_hub
    conn = None
    reject: tuple[int, str] | None = None
    # Authorization + registration happen under one per-session lock. revoke
    # and close take the same lock after committing the database change, so a
    # hello can never be accepted on a credential revoked in between.
    async with hub.session_lock(session_id):
        limits, error_code, reason = _authorize_ws(session_id, role, credential)
        if error_code or limits is None:
            code = {
                "unknown_session": sig.CLOSE_NOT_FOUND,
                "session_ended": sig.CLOSE_SESSION_ENDED,
            }.get(error_code or "", sig.CLOSE_UNAUTHORIZED)
            reject = (code, reason)
        elif role == "publisher":
            conn, existing_watchers = await hub.register_publisher(
                session_id, websocket, allow_control=limits.get("allow_control", False)
            )
            await conn.send(
                "hello_ok",
                {
                    "role": "publisher",
                    "session_id": session_id,
                    "status": "live",
                    "ice_servers": _effective_ice_servers(),
                    "heartbeat_seconds": sig.HEARTBEAT_SECONDS,
                },
            )
            if existing_watchers:
                await hub.notify_publisher_joined(session_id)
                for watcher_id in existing_watchers:
                    await conn.send("watcher_joined", {"watcher_id": watcher_id})
        else:
            watcher_id = limits["watcher_id"]
            try:
                conn = await hub.register_watcher(
                    session_id, watcher_id, websocket, limits["max_watchers"],
                    allow_control=limits.get("allow_control", False),
                )
            except Exception:
                # Capacity store (Redis) unavailable: fail closed with a
                # retryable close code rather than admitting an uncounted watcher.
                reject = (1013, "signaling_capacity_unavailable")
                conn = None
            if reject is not None:
                pass
            elif conn is None:
                reject = (sig.CLOSE_TOO_MANY_WATCHERS, "too_many_watchers")
            else:
                await conn.send(
                    "hello_ok",
                    {
                        "role": "watcher",
                        "session_id": session_id,
                        "status": limits["status"],
                        "watcher_id": watcher_id,
                        "allow_control": limits.get("allow_control", False),
                        "ice_servers": _effective_ice_servers(),
                        "heartbeat_seconds": sig.HEARTBEAT_SECONDS,
                    },
                )
    if reject is not None:
        await _close_quietly(websocket, reject[0], reject[1])
        return
    assert conn is not None

    # 2. Relay loop.
    try:
        while True:
            # Both publisher and watcher connections must send application
            # heartbeats (or other signaling frames) within the idle window.
            # Without this timeout a dead publisher can remain registered
            # indefinitely and leave watchers attached to a stale session.
            try:
                message = await asyncio.wait_for(
                    websocket.receive(), timeout=sig.WATCHER_IDLE_SECONDS
                )
            except asyncio.TimeoutError:
                await conn.send("error", {"code": "heartbeat_timeout", "message": "Heartbeat timeout"})
                await conn.close(sig.CLOSE_HEARTBEAT_TIMEOUT, "heartbeat_timeout")
                break
            if message.get("type") == "websocket.disconnect":
                break
            raw = message.get("text")
            if raw is None:
                await conn.send("error", {"code": "text_frames_only", "message": "Binary frames are not supported"})
                await conn.close(sig.CLOSE_POLICY_VIOLATION, "text_frames_only")
                break
            try:
                message_type, payload = sig.parse_envelope(raw)
            except sig.SignalingError as exc:
                await conn.send("error", {"code": exc.code, "message": exc.message})
                if exc.code in {"invalid_envelope", "message_too_large"}:
                    await conn.close(sig.CLOSE_POLICY_VIOLATION, exc.code)
                    break
                continue
            # Touch commands are limited by their own per-watcher token bucket in
            # relay_from_watcher; do not hard-close the video signaling socket.
            if message_type != "control" and not conn.allow_message():
                await conn.send("error", {"code": "rate_limited", "message": "Too many signaling messages"})
                await conn.close(sig.CLOSE_POLICY_VIOLATION, "rate_limited")
                break
            await hub.touch_presence(conn)
            try:
                if message_type == "ping":
                    await conn.send("pong", {})
                elif conn.role == "publisher":
                    await hub.relay_from_publisher(conn, message_type, payload)
                else:
                    await hub.relay_from_watcher(conn, message_type, payload)
            except sig.SignalingError as exc:
                await conn.send("error", {"code": exc.code, "message": exc.message})
                if exc.code in {"invalid_envelope", "message_too_large"}:
                    await conn.close(sig.CLOSE_POLICY_VIOLATION, exc.code)
                    break
    except WebSocketDisconnect:
        pass
    except RuntimeError:
        # Starlette raises RuntimeError when receiving after a close frame.
        pass
    finally:
        await hub.unregister(conn)