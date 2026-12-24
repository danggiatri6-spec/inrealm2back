"""Signaling hub resilience: cross-worker routing, revoke safety, idle sweeps."""
from __future__ import annotations

import asyncio
import unittest

from backend.app.services import stream_signaling as sig


class FakeWS:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.closed: tuple[int, str] | None = None
        self.close_calls = 0

    async def send_text(self, raw: str) -> None:
        import json

        self.sent.append(json.loads(raw))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = (code, reason)
        self.close_calls += 1

    def types(self) -> list[str]:
        return [item["type"] for item in self.sent]

    def payloads(self, message_type: str) -> list[dict]:
        return [item["payload"] for item in self.sent if item["type"] == message_type]


async def wait_until(predicate, timeout: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition not reached before timeout")
        await asyncio.sleep(0.01)


class InMemoryBusTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_hubs_share_presence_and_relay_signaling(self) -> None:
        bus = sig.InMemorySignalingBus()
        hub_a = sig.SignalingHub(bus=bus, instance_id="worker-a")
        hub_b = sig.SignalingHub(bus=bus, instance_id="worker-b")
        pub_ws, watch_ws = FakeWS(), FakeWS()

        pub_conn, existing = await hub_a.register_publisher("ss_multi", pub_ws)
        self.assertEqual(existing, [])
        watch_conn = await hub_b.register_watcher("ss_multi", "view_1", watch_ws, 1)
        self.assertIsNotNone(watch_conn)
        await wait_until(lambda: "watcher_joined" in pub_ws.types())
        self.assertEqual(pub_ws.payloads("watcher_joined")[-1]["watcher_id"], "view_1")
        self.assertEqual(await hub_a.total_watcher_count("ss_multi"), 1)
        self.assertEqual(await hub_b.total_watcher_count("ss_multi"), 1)

        await hub_a.notify_publisher_joined("ss_multi")
        await wait_until(lambda: "publisher_joined" in watch_ws.types())

        await hub_a.relay_from_publisher(pub_conn, "offer", {"to": "view_1", "sdp": "v=0\r\no=- 1 1 IN IP4 0.0.0.0\r\n"})
        await wait_until(lambda: "offer" in watch_ws.types())
        self.assertTrue(watch_ws.payloads("offer")[-1]["sdp"].startswith("v=0"))

        await hub_b.relay_from_watcher(watch_conn, "answer", {"sdp": "v=0\r\no=- 2 2 IN IP4 0.0.0.0\r\n"})
        await wait_until(lambda: "answer" in pub_ws.types())
        answer = pub_ws.payloads("answer")[-1]
        self.assertEqual(answer["from"], "view_1")
        self.assertTrue(answer["sdp"].startswith("v=0"))

        candidate = {"candidate": "candidate:1 1 udp 1 127.0.0.1 1234 typ host", "sdpMid": "0", "sdpMLineIndex": 0}
        await hub_b.relay_from_watcher(watch_conn, "ice", {"candidate": candidate})
        await wait_until(lambda: "ice" in pub_ws.types())
        self.assertEqual(pub_ws.payloads("ice")[-1]["from"], "view_1")
        await hub_a.relay_from_publisher(pub_conn, "ice", {"to": "view_1", "candidate": None})
        await wait_until(lambda: len(watch_ws.payloads("ice")) >= 1)
        self.assertIsNone(watch_ws.payloads("ice")[-1]["candidate"])

        await hub_b.relay_from_watcher(watch_conn, "set_quality", {"preset": "720p30"})
        await wait_until(lambda: "set_quality" in pub_ws.types())
        await hub_a.relay_from_publisher(pub_conn, "set_quality_result", {"to": "view_1", "preset": "720p30", "applied": True})
        await wait_until(lambda: "set_quality_result" in watch_ws.types())
        self.assertEqual(watch_ws.payloads("set_quality_result")[-1], {"preset": "720p30", "applied": True})

        # Capacity is enforced across workers.
        self.assertIsNone(await hub_a.register_watcher("ss_multi", "view_2", FakeWS(), 1))

        # Unknown remote watcher returns the same error as a local miss.
        await hub_a.relay_from_publisher(pub_conn, "bye", {"to": "view_missing"})
        self.assertEqual(pub_ws.payloads("error")[-1]["code"], "unknown_watcher")

        # Revoking on the publisher's worker closes the watcher on the other worker.
        await hub_a.disconnect_watchers("ss_multi")
        await wait_until(lambda: watch_ws.closed is not None)
        self.assertIn("viewers_revoked", watch_ws.types())
        self.assertEqual(watch_ws.closed[0], sig.CLOSE_UNAUTHORIZED)
        await wait_until(lambda: "watcher_left" in pub_ws.types())
        self.assertEqual(await hub_a.total_watcher_count("ss_multi"), 0)

        # The slot is released and session end reaches the other worker too.
        watch_ws2 = FakeWS()
        second = await hub_b.register_watcher("ss_multi", "view_3", watch_ws2, 1)
        self.assertIsNotNone(second)
        await hub_a.end_session("ss_multi")
        await wait_until(lambda: watch_ws2.closed is not None)
        self.assertEqual(watch_ws2.closed[0], sig.CLOSE_SESSION_ENDED)
        self.assertIn("session_ended", watch_ws2.types())
        self.assertEqual(pub_ws.closed[0], sig.CLOSE_SESSION_ENDED)

    async def test_stale_watcher_is_swept_and_slot_released(self) -> None:
        now = [100.0]
        hub = sig.SignalingHub(watcher_idle_seconds=10.0, clock=lambda: now[0])
        pub_ws, watch_ws = FakeWS(), FakeWS()
        conn_p, _ = await hub.register_publisher("ss_idle", pub_ws)
        conn_w = await hub.register_watcher("ss_idle", "view_1", watch_ws, 1)
        self.assertIsNotNone(conn_w)
        self.assertEqual(hub.watcher_count("ss_idle"), 1)

        now[0] = 109.0
        self.assertEqual(await hub.sweep_stale(), 0)
        now[0] = 111.0
        self.assertEqual(await hub.sweep_stale(), 1)
        self.assertEqual(watch_ws.closed, (sig.CLOSE_HEARTBEAT_TIMEOUT, "heartbeat_timeout"))
        self.assertEqual(pub_ws.payloads("watcher_left")[-1], {"watcher_id": "view_1"})
        self.assertEqual(hub.watcher_count("ss_idle"), 0)
        replaced = await hub.register_watcher("ss_idle", "view_2", FakeWS(), 1)
        self.assertIsNotNone(replaced)
        _ = conn_p


class RedisBusTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        try:
            import fakeredis
            import fakeredis.aioredis as fake_aioredis
        except ImportError:  # pragma: no cover - optional test dependency
            self.skipTest("fakeredis is required for Redis signaling bus tests")
        self.server = fakeredis.FakeServer()
        self.fake_aioredis = fake_aioredis

    async def test_redis_pubsub_relays_between_two_workers(self) -> None:
        client_a = self.fake_aioredis.FakeRedis(server=self.server, decode_responses=True)
        client_b = self.fake_aioredis.FakeRedis(server=self.server, decode_responses=True)
        bus_a = sig.RedisSignalingBus(client_a)
        bus_b = sig.RedisSignalingBus(client_b)
        hub_a = sig.SignalingHub(bus=bus_a, instance_id="worker-a")
        hub_b = sig.SignalingHub(bus=bus_b, instance_id="worker-b")
        await bus_a.start()
        await bus_b.start()
        try:
            pub_ws, watch_ws = FakeWS(), FakeWS()
            pub_conn, _ = await hub_a.register_publisher("ss_redis", pub_ws)
            watch_conn = await hub_b.register_watcher("ss_redis", "view_1", watch_ws, 2)
            self.assertIsNotNone(watch_conn)
            await wait_until(lambda: "watcher_joined" in pub_ws.types())
            await wait_until(lambda: "watcher_joined" in pub_ws.types())
            count = await asyncio.wait_for(hub_a.total_watcher_count("ss_redis"), timeout=3)
            self.assertEqual(count, 1)

            await hub_a.relay_from_publisher(pub_conn, "offer", {"to": "view_1", "sdp": "v=0\r\n"})
            await wait_until(lambda: "offer" in watch_ws.types())
            await hub_b.relay_from_watcher(watch_conn, "answer", {"sdp": "v=0\r\n"})
            await wait_until(lambda: "answer" in pub_ws.types())
            self.assertEqual(pub_ws.payloads("answer")[-1]["from"], "view_1")

            await hub_a.disconnect_watchers("ss_redis")
            await wait_until(lambda: watch_ws.closed is not None)
            self.assertEqual(watch_ws.closed[0], sig.CLOSE_UNAUTHORIZED)
            self.assertIn("viewers_revoked", watch_ws.types())
            await wait_until(lambda: "watcher_left" in pub_ws.types())
            self.assertEqual(await asyncio.wait_for(hub_a.total_watcher_count("ss_redis"), timeout=3), 0)

            # A fresh watcher after revoke still works on the other worker.
            watch_ws2 = FakeWS()
            self.assertIsNotNone(await hub_b.register_watcher("ss_redis", "view_2", watch_ws2, 2))
            await hub_a.end_session("ss_redis")
            await wait_until(lambda: watch_ws2.closed is not None)
            self.assertEqual(watch_ws2.closed[0], sig.CLOSE_SESSION_ENDED)
            self.assertIn("session_ended", watch_ws2.types())
        finally:
            await bus_a.stop()
            await bus_b.stop()


if __name__ == "__main__":
    unittest.main()