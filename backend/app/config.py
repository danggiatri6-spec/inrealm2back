"""Runtime configuration for InRealm2 Cloud."""
from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = Path(os.getenv("INREALM_DATA_DIR", ROOT / "data"))
STORAGE_DIR = DATA_DIR / "storage"
DB_PATH = DATA_DIR / "inrealm2.db"

APP_ENV = os.getenv("INREALM_ENV", "development").strip().lower()
if APP_ENV not in {"development", "test", "production"}:
    raise RuntimeError(
        "INREALM_ENV must be one of: development, test, production"
    )
OWNER_API_KEY = os.getenv("INREALM_OWNER_API_KEY")
if APP_ENV != "production" and not OWNER_API_KEY:
    OWNER_API_KEY = "dev-owner-key-change-me"

INREALM_CHECKOUT_SECRET = os.getenv("INREALM_CHECKOUT_SECRET")
# Viewer identity uses opaque per-session tokens provisioned server-side.
VIEWER_SESSION_TTL_SECONDS = int(os.getenv("INREALM_VIEWER_SESSION_TTL", str(30 * 24 * 3600)))
VIEWER_SESSION_MIN_TTL_SECONDS = 300
VIEWER_SESSION_MAX_TTL_SECONDS = 90 * 24 * 3600
if not (VIEWER_SESSION_MIN_TTL_SECONDS <= VIEWER_SESSION_TTL_SECONDS <= VIEWER_SESSION_MAX_TTL_SECONDS):
    raise RuntimeError("INREALM_VIEWER_SESSION_TTL must be between 300 and 7776000 seconds")
if APP_ENV == "production" and not INREALM_CHECKOUT_SECRET:
    raise RuntimeError("INREALM_CHECKOUT_SECRET must be set in production")
if APP_ENV == "production" and len(INREALM_CHECKOUT_SECRET) < 32:
    raise RuntimeError("INREALM_CHECKOUT_SECRET must contain at least 32 characters")

PROVISIONING_KEY = os.getenv("INREALM_PROVISIONING_KEY")
if APP_ENV == "production" and not PROVISIONING_KEY:
    raise RuntimeError("INREALM_PROVISIONING_KEY must be set in production")
if APP_ENV == "production" and len(PROVISIONING_KEY) < 32:
    raise RuntimeError("INREALM_PROVISIONING_KEY must contain at least 32 characters")

REDIS_URL = os.getenv("INREALM_REDIS_URL")
if APP_ENV == "production" and not REDIS_URL:
    raise RuntimeError("INREALM_REDIS_URL must be set in production")
if APP_ENV == "production" and not REDIS_URL.startswith("rediss://"):
    raise RuntimeError("Production Redis connections must use rediss:// TLS")

DATABASE_URL = os.getenv("INREALM_DATABASE_URL") or f"sqlite:///{DB_PATH}"
if APP_ENV == "production" and not os.getenv("INREALM_DATABASE_URL"):
    raise RuntimeError("INREALM_DATABASE_URL must be set in production")
if APP_ENV == "production" and not DATABASE_URL.startswith("postgresql+psycopg://"):
    raise RuntimeError("Production database must use the PostgreSQL psycopg driver")
if APP_ENV == "production":
    ssl_modes = parse_qs(urlsplit(DATABASE_URL).query).get("sslmode", [])
    if not ssl_modes or ssl_modes[-1].lower() not in {"require", "verify-ca", "verify-full"}:
        raise RuntimeError("Production PostgreSQL URL must use sslmode=require, verify-ca, or verify-full")

PUBLIC_BASE_URL = os.getenv("INREALM_PUBLIC_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
PUBLIC_VIEWER_BASE_URL = os.getenv(
    "INREALM_VIEWER_BASE_URL",
    "http://127.0.0.1:3000",
).rstrip("/")


def _require_https_origin(value: str, setting: str) -> None:
    """Require a bare HTTPS origin for URLs used to construct public links."""
    try:
        parsed = urlsplit(value)
        # Accessing .port also validates malformed/out-of-range port values.
        _ = parsed.port
    except ValueError as exc:
        raise RuntimeError(f"{setting} must be a valid HTTPS origin") from exc
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise RuntimeError(f"{setting} must be a bare HTTPS origin without credentials, path, query, or fragment")


def _require_https_cors_origin(value: str) -> None:
    """CORS Origin values are scheme + authority only; paths are never valid."""
    try:
        parsed = urlsplit(value)
        _ = parsed.port
    except ValueError as exc:
        raise RuntimeError("INREALM_CORS_ORIGINS must contain valid HTTPS origins") from exc
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise RuntimeError("INREALM_CORS_ORIGINS must contain exact HTTPS origins without credentials, paths, queries, or fragments")

if APP_ENV == "production":
    if not os.getenv("INREALM_PUBLIC_BASE_URL") or not os.getenv("INREALM_VIEWER_BASE_URL"):
        raise RuntimeError(
            "INREALM_PUBLIC_BASE_URL and INREALM_VIEWER_BASE_URL must be explicitly set in production"
        )
    _require_https_origin(PUBLIC_BASE_URL, "INREALM_PUBLIC_BASE_URL")
    _require_https_origin(PUBLIC_VIEWER_BASE_URL, "INREALM_VIEWER_BASE_URL")

CORS_ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv(
        "INREALM_CORS_ORIGINS",
        "http://127.0.0.1:3000,http://localhost:3000",
    ).split(",")
    if origin.strip()
]
if APP_ENV == "production":
    if not os.getenv("INREALM_CORS_ORIGINS") or not CORS_ALLOWED_ORIGINS:
        raise RuntimeError("INREALM_CORS_ORIGINS must be explicitly set in production")
    for origin in CORS_ALLOWED_ORIGINS:
        _require_https_cors_origin(origin)
for _official_origin in ("https://inrealm.cc", "https://www.inrealm.cc", "https://inrealm2-web.onrender.com"):
    if _official_origin not in CORS_ALLOWED_ORIGINS:
        CORS_ALLOWED_ORIGINS.append(_official_origin)

PREVIEW_TICKET_TTL = int(os.getenv("INREALM_PREVIEW_TICKET_TTL", "300"))
ASSET_GRANT_TTL = int(os.getenv("INREALM_ASSET_GRANT_TTL", "300"))
# Gateway aggregate ceiling and per-avatar ceiling are enforced together.
REGION_PRESENCE_RATE_PER_MINUTE = int(os.getenv("INREALM_PRESENCE_RATE", "300"))
REGION_PRESENCE_AVATAR_RATE_PER_MINUTE = int(os.getenv("INREALM_PRESENCE_AVATAR_RATE", "30"))
MAX_ASSET_BYTES = 64 * 1024 * 1024
DB_POOL_SIZE = int(os.getenv("INREALM_DB_POOL_SIZE", "5"))
DB_MAX_OVERFLOW = int(os.getenv("INREALM_DB_MAX_OVERFLOW", "5"))
DB_POOL_TIMEOUT = float(os.getenv("INREALM_DB_POOL_TIMEOUT", "30"))
DB_POOL_RECYCLE = int(os.getenv("INREALM_DB_POOL_RECYCLE", "1800"))
if DB_POOL_SIZE < 1 or DB_MAX_OVERFLOW < 0 or DB_POOL_TIMEOUT <= 0 or DB_POOL_RECYCLE < 0:
    raise RuntimeError("Database pool settings must be positive (overflow/recycle may be zero)")
OWNER_STORAGE_QUOTA_BYTES = int(os.getenv("INREALM_OWNER_STORAGE_QUOTA_BYTES", str(10 * 1024 * 1024 * 1024)))
if OWNER_STORAGE_QUOTA_BYTES <= 0:
    raise RuntimeError("INREALM_OWNER_STORAGE_QUOTA_BYTES must be positive")
STORAGE_BACKEND = os.getenv("INREALM_STORAGE_BACKEND", "local").strip().lower()
S3_BUCKET = os.getenv("INREALM_S3_BUCKET")
S3_REGION = os.getenv("INREALM_S3_REGION", "us-east-1")
S3_ENDPOINT_URL = os.getenv("INREALM_S3_ENDPOINT_URL")
ASSET_ALLOWED_HOSTS = {host.strip().lower() for host in os.getenv("INREALM_ASSET_ALLOWED_HOSTS", "").split(",") if host.strip()}
if APP_ENV == "production" and not ASSET_ALLOWED_HOSTS:
    raise RuntimeError("INREALM_ASSET_ALLOWED_HOSTS must list trusted HTTPS asset hostnames in production")
S3_PREFIX = os.getenv("INREALM_S3_PREFIX", "inrealm2/assets").strip("/")

if STORAGE_BACKEND not in {"local", "s3"}:
    raise RuntimeError("INREALM_STORAGE_BACKEND must be either local or s3")
if APP_ENV == "production":
    if STORAGE_BACKEND != "s3":
        raise RuntimeError("Production storage must use the private S3-compatible object store")
    if not S3_BUCKET:
        raise RuntimeError("INREALM_S3_BUCKET must be set when S3 storage is enabled")
    if S3_ENDPOINT_URL and not S3_ENDPOINT_URL.startswith("https://"):
        raise RuntimeError("Production S3-compatible endpoints must use HTTPS")

STORAGE_DIR.mkdir(parents=True, exist_ok=True)
DATA_DIR.mkdir(parents=True, exist_ok=True)


# Mobile WebRTC stream gateway. Production must supply TURN/STUN so phones
# behind carrier NAT can establish media paths reliably.
STREAM_TICKET_TTL = int(os.getenv("INREALM_STREAM_TICKET_TTL", "120"))
STREAM_CREDENTIAL_TTL = int(os.getenv("INREALM_STREAM_CREDENTIAL_TTL", "900"))
STREAM_SESSION_TTL = int(os.getenv("INREALM_STREAM_SESSION_TTL", "43200"))
STREAM_MAX_WATCHERS = int(os.getenv("INREALM_STREAM_MAX_WATCHERS", "1"))
STREAM_HELLO_TIMEOUT = float(os.getenv("INREALM_STREAM_HELLO_TIMEOUT", "5"))
STREAM_HEARTBEAT_SECONDS = float(os.getenv("INREALM_STREAM_HEARTBEAT_SECONDS", "20"))
STREAM_WATCHER_IDLE_SECONDS = float(os.getenv("INREALM_STREAM_WATCHER_IDLE_SECONDS", str(STREAM_HEARTBEAT_SECONDS * 3)))
STREAM_CONTROL_MAX_PER_SEC = float(os.getenv("INREALM_STREAM_CONTROL_MAX_PER_SEC", "30"))
STREAM_CONTROL_BURST = int(os.getenv("INREALM_STREAM_CONTROL_BURST", "60"))
if STREAM_TICKET_TTL <= 0 or STREAM_CREDENTIAL_TTL <= 0 or STREAM_SESSION_TTL <= 0:
    raise RuntimeError("INREALM_STREAM_* TTL settings must be positive")
if not 1 <= STREAM_MAX_WATCHERS <= 4:
    raise RuntimeError("INREALM_STREAM_MAX_WATCHERS must be between 1 and 4")
if STREAM_HEARTBEAT_SECONDS <= 0 or STREAM_WATCHER_IDLE_SECONDS < STREAM_HEARTBEAT_SECONDS:
    raise RuntimeError("INREALM_STREAM_WATCHER_IDLE_SECONDS must be >= STREAM_HEARTBEAT_SECONDS > 0")
if STREAM_CONTROL_MAX_PER_SEC <= 0 or STREAM_CONTROL_BURST < 1:
    raise RuntimeError("INREALM_STREAM_CONTROL_MAX_PER_SEC must be > 0 and BURST >= 1")


def _parse_stream_ice_servers(raw: str) -> list[dict]:
    if not raw.strip():
        return []
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError("INREALM_STREAM_ICE_SERVERS must be valid JSON") from exc
    if not isinstance(parsed, list):
        raise RuntimeError("INREALM_STREAM_ICE_SERVERS must be a JSON array")
    servers: list[dict] = []
    for entry in parsed:
        if not isinstance(entry, dict) or set(entry) - {"urls", "username", "credential"}:
            raise RuntimeError("ICE server entries must contain only urls/username/credential")
        urls = entry.get("urls")
        if isinstance(urls, str):
            urls = [urls]
        if not isinstance(urls, list) or not urls or not all(
            isinstance(url, str) and url.startswith(("stun:", "stuns:", "turn:", "turns:"))
            for url in urls
        ):
            raise RuntimeError("ICE server urls must be STUN/TURN URIs")
        server = {"urls": urls}
        if "username" in entry:
            server["username"] = str(entry["username"])
        if "credential" in entry:
            server["credential"] = str(entry["credential"])
        servers.append(server)
    return servers


def _validate_production_turn(servers: list[dict]) -> None:
    """Require a TURN relay; production credentials are generated per viewer ticket."""
    for server in servers:
        urls = server.get("urls", [])
        if isinstance(urls, str):
            urls = [urls]
        if any(url.startswith(("turn:", "turns:")) for url in urls):
            return
    raise RuntimeError(
        "Production INREALM_STREAM_ICE_SERVERS must include at least one TURN/TURNS URL; "
        "STUN-only is not sufficient"
    )


STREAM_ENABLED = os.getenv("INREALM_STREAM_ENABLED", "false").strip().lower() in {"1", "true", "yes"}
STREAM_ICE_SERVERS = _parse_stream_ice_servers(os.getenv("INREALM_STREAM_ICE_SERVERS", ""))
STREAM_TURN_SHARED_SECRET = os.getenv("INREALM_STREAM_TURN_SHARED_SECRET", "")
if APP_ENV == "production" and (STREAM_ENABLED or STREAM_ICE_SERVERS):
    if not STREAM_ICE_SERVERS:
        raise RuntimeError("INREALM_STREAM_ICE_SERVERS must configure STUN/TURN in production")
    _validate_production_turn(STREAM_ICE_SERVERS)
    if len(STREAM_TURN_SHARED_SECRET) < 32:
        raise RuntimeError(
            "INREALM_STREAM_TURN_SHARED_SECRET must contain at least 32 characters "
            "and match the TURN server static-auth-secret"
        )
