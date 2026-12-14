from __future__ import annotations

import unittest
from unittest.mock import patch

from fastapi import HTTPException

from backend.app.services import rate_limit


class FakeRedis:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def eval(self, *args):
        self.calls.append(args)
        return next(self.responses)


class RateLimitTests(unittest.TestCase):
    def test_local_limiter_rejects_requests_over_limit(self) -> None:
        key = "unit-test-" + self.id()
        with patch.object(rate_limit, "REDIS_URL", None), patch.object(rate_limit, "APP_ENV", "test"):
            rate_limit.check_rate(key, limit=1, window_s=60)
            with self.assertRaises(HTTPException) as ctx:
                rate_limit.check_rate(key, limit=1, window_s=60)
        self.assertEqual(ctx.exception.status_code, 429)

    def test_redis_sliding_window_rejects_after_limit(self) -> None:
        fake = FakeRedis([1, 0])
        with patch.object(rate_limit, "REDIS_URL", "redis://fake"), patch.object(
            rate_limit, "_get_redis", return_value=fake
        ):
            rate_limit.check_rate("redis-test", limit=1, window_s=60)
            with self.assertRaises(HTTPException) as ctx:
                rate_limit.check_rate("redis-test", limit=1, window_s=60)
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertEqual(len(fake.calls), 2)

    def test_multiple_scopes_use_one_atomic_redis_script(self) -> None:
        fake = FakeRedis([1])
        with patch.object(rate_limit, "REDIS_URL", "redis://fake"), patch.object(
            rate_limit, "_get_redis", return_value=fake
        ):
            rate_limit.check_rate_scopes(
                [("gateway:gw-1", 300), ("avatar:gw-1:hash", 30)],
                window_s=60,
            )
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(fake.calls[0][0], rate_limit._MULTI_REDIS_SCRIPT)
        self.assertEqual(fake.calls[0][1], 2)

    def test_multiple_scopes_reject_when_either_scope_is_full(self) -> None:
        fake = FakeRedis([0])
        with patch.object(rate_limit, "REDIS_URL", "redis://fake"), patch.object(
            rate_limit, "_get_redis", return_value=fake
        ):
            with self.assertRaises(HTTPException) as ctx:
                rate_limit.check_rate_scopes(
                    [("gateway:gw-2", 300), ("avatar:gw-2:hash", 30)]
                )
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertEqual(len(fake.calls), 1)

    def test_redis_failure_fails_closed_in_production(self) -> None:
        with patch.object(rate_limit, "REDIS_URL", "redis://unavailable"), patch.object(
            rate_limit, "APP_ENV", "production"
        ), patch.object(rate_limit, "_get_redis", side_effect=RuntimeError("offline")):
            with self.assertRaises(HTTPException) as ctx:
                rate_limit.check_rate("redis-down", limit=5, window_s=60)
        self.assertEqual(ctx.exception.status_code, 503)


if __name__ == "__main__":
    unittest.main()
