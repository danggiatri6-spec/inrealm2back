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



class PublisherLeaseRedis:
    def __init__(self, *, fail_eval: bool = False) -> None:
        self.fail_eval = fail_eval
        self.eval_calls: list[tuple] = []
        self.get_calls = 0
        self.delete_calls = 0
        self.pexpire_calls = 0

    async def eval(self, *args):
        self.eval_calls.append(args)
        if self.fail_eval:
            raise RuntimeError("EVAL unavailable")
        return 1

    async def get(self, *args):
        self.get_calls += 1
        return "worker-old"

    async def delete(self, *args):
        self.delete_calls += 1

    async def pexpire(self, *args):
        self.pexpire_calls += 1


class RedisPublisherLeaseTests(unittest.IsolatedAsyncioTestCase):
    async def test_publisher_touch_uses_atomic_compare_and_expire(self) -> None:
        client = PublisherLeaseRedis()
        bus = RedisSignalingBus(client)

        await bus.publisher_touch("session-a", "worker-old", 5000)

        self.assertEqual(len(client.eval_calls), 1)
        self.assertIn("PEXPIRE", client.eval_calls[0][0])
        self.assertEqual(client.get_calls, 0)
        self.assertEqual(client.pexpire_calls, 0)

    async def test_publisher_clear_uses_atomic_compare_and_delete(self) -> None:
        client = PublisherLeaseRedis()
        bus = RedisSignalingBus(client)

        await bus.publisher_clear("session-a", "worker-old")

        self.assertEqual(len(client.eval_calls), 1)
        self.assertIn("DEL", client.eval_calls[0][0])
        self.assertEqual(client.get_calls, 0)
        self.assertEqual(client.delete_calls, 0)

    async def test_publisher_lease_eval_failure_does_not_use_racy_fallback(self) -> None:
        client = PublisherLeaseRedis(fail_eval=True)
        bus = RedisSignalingBus(client)

        await bus.publisher_clear("session-a", "worker-old")
        await bus.publisher_touch("session-a", "worker-old", 5000)

        self.assertEqual(len(client.eval_calls), 2)
        self.assertEqual(client.get_calls, 0)
        self.assertEqual(client.delete_calls, 0)
        self.assertEqual(client.pexpire_calls, 0)




if __name__ == "__main__":
    unittest.main()
