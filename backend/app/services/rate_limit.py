"""Atomic distributed rate limiting with Redis; memory fallback is development-only."""
from __future__ import annotations

import secrets
import time
from collections import defaultdict, deque

from fastapi import HTTPException, status

from ..config import APP_ENV, REDIS_URL, REGION_PRESENCE_RATE_PER_MINUTE

_buckets: dict[str, deque[float]] = defaultdict(deque)
_redis_client = None

# A sorted-set sliding window is shared across all Cloud API workers/instances.
_REDIS_SCRIPT = """
local key = KEYS[1]
local now_ms = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]
redis.call('ZREMRANGEBYSCORE', key, 0, now_ms - window_ms)
local count = redis.call('ZCARD', key)
if count >= limit then
    return 0
end
redis.call('ZADD', key, now_ms, member)
redis.call('PEXPIRE', key, window_ms)
return 1
"""


def _get_redis():
    global _redis_client
    if _redis_client is None and REDIS_URL:
        import redis

        _redis_client = redis.Redis.from_url(REDIS_URL, decode_responses=True)
    return _redis_client


def check_rate(key: str, limit: int = REGION_PRESENCE_RATE_PER_MINUTE, window_s: int = 60) -> None:
    check_rate_scopes([(key, limit)], window_s)


_MULTI_REDIS_SCRIPT = """
local now_ms = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local scope_count = #KEYS
for i = 1, scope_count do
    local limit = tonumber(ARGV[2 + i])
    redis.call('ZREMRANGEBYSCORE', KEYS[i], 0, now_ms - window_ms)
    if redis.call('ZCARD', KEYS[i]) >= limit then
        return 0
    end
end
for i = 1, scope_count do
    redis.call('ZADD', KEYS[i], now_ms, ARGV[2 + scope_count + i])
    redis.call('PEXPIRE', KEYS[i], window_ms)
end
return 1
"""


def check_rate_scopes(scopes: list[tuple[str, int]], window_s: int = 60) -> None:
    if not scopes or window_s < 1 or any(limit < 1 for _, limit in scopes):
        raise ValueError("Rate limits, scopes, and window must be positive")
    if REDIS_URL:
        try:
            client = _get_redis()
            now_ms = int(time.time() * 1000)
            keys = [f"inrealm:ratelimit:{key}" for key, _ in scopes]
            limits = [limit for _, limit in scopes]
            members = [secrets.token_hex(12) for _ in scopes]
            if len(scopes) == 1:
                allowed = client.eval(
                    _REDIS_SCRIPT, 1, keys[0], now_ms, window_s * 1000,
                    limits[0], members[0],
                )
            else:
                allowed = client.eval(
                    _MULTI_REDIS_SCRIPT, len(keys), *keys,
                    now_ms, window_s * 1000, *limits, *members,
                )
            if int(allowed) == 1:
                return
            raise HTTPException(status_code=429, detail="Rate limit exceeded")
        except HTTPException:
            raise
        except Exception as exc:
            if APP_ENV == "production":
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Rate limiting service unavailable",
                ) from exc
    if APP_ENV == "production":
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Distributed rate limiting is not configured",
        )
    now = time.monotonic()
    for key, limit in scopes:
        bucket = _buckets[key]
        while bucket and now - bucket[0] > window_s:
            bucket.popleft()
        if len(bucket) >= limit:
            raise HTTPException(status_code=429, detail="Rate limit exceeded")
    for key, _ in scopes:
        _buckets[key].append(now)


