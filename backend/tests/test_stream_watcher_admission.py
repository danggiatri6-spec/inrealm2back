from __future__ import annotations

import unittest

from app.services.stream_signaling import RedisSignalingBus


class FakeRedis:
    def __init__(self, *, eval_result: int = 1, fail_eval: bool = False) -> None:
        self.eval_result = eval_result
        self.fail_eval = fail_eval
        self.eval_calls = 0
        self.non_atomic_calls = 0

    async def eval(self, *args):
        self.eval_calls += 1
        if self.fail_eval:
            raise RuntimeError("EVAL unavailable")
        return self.eval_result

    async def zremrangebyscore(self, *args):
        self.non_atomic_calls += 1

    async def zcard(self, *args):
        self.non_atomic_calls += 1
        return 0

    async def zadd(self, *args, **kwargs):
        self.non_atomic_calls += 1

    async def hset(self, *args, **kwargs):
        self.non_atomic_calls += 1

    async def pexpire(self, *args):
        self.non_atomic_calls += 1


class RedisWatcherAdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def test_atomic_admission_accepts_when_lua_returns_one(self) -> None:
        client = FakeRedis(eval_result=1)
        bus = RedisSignalingBus(client)

        admitted = await bus.watcher_join(
            "session-a", "watcher-a", "worker-a", max_watchers=1, expires_at_ms=9999999999999
        )

        self.assertTrue(admitted)
        self.assertEqual(client.eval_calls, 1)
        self.assertEqual(client.non_atomic_calls, 0)

    async def test_atomic_admission_rejects_when_capacity_is_full(self) -> None:
        client = FakeRedis(eval_result=0)
        bus = RedisSignalingBus(client)

        admitted = await bus.watcher_join(
            "session-a", "watcher-b", "worker-b", max_watchers=1, expires_at_ms=9999999999999
        )

        self.assertFalse(admitted)
        self.assertEqual(client.non_atomic_calls, 0)

    async def test_redis_eval_failure_fails_closed_without_non_atomic_fallback(self) -> None:
        client = FakeRedis(fail_eval=True)
        bus = RedisSignalingBus(client)

        with self.assertRaisesRegex(RuntimeError, "Atomic Redis watcher admission"):
            await bus.watcher_join(
                "session-a", "watcher-a", "worker-a", max_watchers=1, expires_at_ms=9999999999999
            )

        self.assertEqual(client.eval_calls, 1)
        self.assertEqual(client.non_atomic_calls, 0)


if __name__ == "__main__":
    unittest.main()
