"""Authentication for Admin API and LSL-native SHA256 signature verification."""
from __future__ import annotations

import hashlib
import hmac
import time
from typing import Annotated

from fastapi import Header, HTTPException, status

from .config import ADMIN_API_KEY, SL_MAX_SKEW_SECONDS, SL_SHARED_SECRET


def require_admin(
    authorization: Annotated[str | None, Header()] = None,
    x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
) -> str:
    token = None
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    elif x_api_key:
        token = x_api_key.strip()

    if not token or not hmac.compare_digest(token, ADMIN_API_KEY):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing admin API key",
        )
    return "admin"


def compute_sl_signature(*parts: str | int) -> str:
    """Matches LSL native llSHA256String(SHARED_SECRET + ':' + part1 + ':' + ...)."""
    raw = ":".join([SL_SHARED_SECRET, *(str(p) for p in parts)])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def verify_sl_signature(timestamp: int, provided_sig: str, *parts: str | int) -> None:
    now_ts = int(time.time())
    if abs(now_ts - int(timestamp)) > SL_MAX_SKEW_SECONDS:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="SL request timestamp expired or skewed",
        )
    expected = compute_sl_signature(timestamp, *parts)
    if not provided_sig or not hmac.compare_digest(provided_sig.lower(), expected.lower()):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid SL signature",
        )
