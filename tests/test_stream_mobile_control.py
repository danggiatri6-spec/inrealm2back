"""Mobile touch control relay: permission, type/range validation, rate limit, bus."""
from __future__ import annotations

import asyncio
import json
import unittest


from backend.app.routers.streams import sig as router_sig
from test_stream_gateway import StreamGatewayTestCase, _hello
from test_stream_hub_resilience import FakeWS, wait_until
from backend.app.services import stream_signaling as sig


def _move(x=0.5, y=-0.25, **kw):
    payload = {"command": "move", "args": {"x": x, "y": y, "run": False, "fly": False, "stand_up": False}}
    payload.update(kw)
    return payload


class ControlHubUnitTests(unittest.IsolatedAsyncioTestCase):
    def test_nonfinite_numbers_rejected_by_validator(self) -> None:
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(sig.SignalingError):
                sig.SignalingHub._validate_control({"command": "move", "args": {
                    "x": bad, "y": 0.0, "run": False, "fly": False, "stand_up": False
                }})
    async def test_cross_worker_control_and_events_and_live_toggle(self) -> None:
        bus = sig.InMemorySignalingBus()
        hub_a = sig.SignalingHub(bus=bus, instance_id="worker-a")
        hub_b = sig.SignalingHub(bus=bus, instance_id="worker-b")
        pub_ws, w1_ws, w2_ws = FakeWS(), FakeWS(), FakeWS()

        pub_conn, _ = await hub_a.register_publisher("ss_c", pub_ws, allow_control=True)
        w1_conn = await hub_b.register_watcher("ss_c", "view_1", w1_ws, 3, allow_control=True)
        w2_conn = await hub_b.register_watcher("ss_c", "view_2", w2_ws, 3, allow_control=True)
        assert w1_conn is not None and w2_conn is not None

        await hub_b.relay_from_watcher(w1_conn, "control", _move(x=0.75))
        await wait_until(lambda: "control" in pub_ws.types())
        ctrl = pub_ws.payloads("control")[-1]
        self.assertEqual(ctrl["from"], "view_1")
        self.assertEqual(ctrl["command"], "move")
        self.assertEqual(ctrl["args"]["x"], 0.75)

        # Cross-worker broadcast control_event reaches both remote watchers.
        await hub_a.relay_from_publisher(pub_conn, "control_event", {
            "event_type": "world_state", "data": {"region": "InRealm Test"}
        })
        await wait_until(lambda: "control_event" in w1_ws.types() and "control_event" in w2_ws.types())
        self.assertEqual(w2_ws.payloads("control_event")[-1]["data"]["region"], "InRealm Test")

        # Cross-worker live disable on hub A disables watcher on hub B via bus.
        await hub_a.set_session_control_allowed("ss_c", False)
        await wait_until(lambda: not w2_conn.allow_control)
        with self.assertRaises(sig.SignalingError) as ctx:
            await hub_b.relay_from_watcher(w2_conn, "control", _move())
        self.assertEqual(ctx.exception.code, "control_disabled")

    async def test_control_token_bucket_drops_excess_without_closing_connection(self) -> None:
        now = [1000.0]
        hub = sig.SignalingHub(clock=lambda: now[0])
        hub._control_rate = 10.0
        hub._control_burst = 3.0
        pub_ws = FakeWS()
        pub_conn, _ = await hub.register_publisher("ss_rl", pub_ws, allow_control=True)
        w_ws = FakeWS()
        w_conn = await hub.register_watcher("ss_rl", "view_rl", w_ws, 2, allow_control=True)
        assert w_conn is not None

        # 6 immediate messages with burst=3 -> exactly 3 forwarded, 3 rate_limited, socket open.
        for _ in range(6):
            try:
                await hub.relay_from_watcher(w_conn, "control", _move())
            except sig.SignalingError as exc:
                self.assertEqual(exc.code, "control_rate_limited")
        self.assertEqual(len(pub_ws.payloads("control")), 3)
        self.assertFalse(w_conn.closed)

        # After 0.2s at 10/s two tokens refill.
        now[0] += 0.2
        for _ in range(3):
            try:
                await hub.relay_from_watcher(w_conn, "control", _move())
            except sig.SignalingError:
                pass
        self.assertEqual(len(pub_ws.payloads("control")), 5)


class MobileControlGatewayWSTests(StreamGatewayTestCase):
    def _ticket_cred(self, created: dict) -> str:
        sid = created["id"]
        ticket = self.client.post(
            f"/api/v1/stream/sessions/{sid}/view-tickets",
            headers={"X-InRealm-Stream-Publisher": created["publisher_token"]},
        ).json()["ticket"]
        return self.client.post(f"/api/v1/stream/tickets/{ticket}/redeem").json()["view_credential"]

    def test_default_session_denies_control_without_closing_watch_socket(self) -> None:
        created = self._create_session(allow_control=False).json()
        sid = created["id"]
        cred = self._ticket_cred(created)
        with self.client.websocket_connect(f"/api/v1/stream/sessions/{sid}/signal") as pub_ws:
            pub_ws.send_json(_hello("publisher", created["publisher_token"]))
            pub_ws.receive_json()
            with self.client.websocket_connect(f"/api/v1/stream/sessions/{sid}/signal") as w_ws:
                w_ws.send_json(_hello("watcher", cred))
                hello_ok = w_ws.receive_json()
                self.assertEqual(hello_ok["type"], "hello_ok")
                self.assertEqual(pub_ws.receive_json()["type"], "watcher_joined")

                w_ws.send_json({"v": 1, "type": "control", "payload": _move()})
                err = w_ws.receive_json()
                self.assertEqual(err["type"], "error")
                self.assertEqual(err["payload"]["code"], "control_disabled")

                # Video signaling still works and publisher never got the command.
                w_ws.send_json({"v": 1, "type": "ping", "payload": {}})
                self.assertEqual(w_ws.receive_json()["type"], "pong")

    def test_allow_control_validates_types_ranges_and_strips_spoofed_fields(self) -> None:
        created = self._create_session(allow_control=True, max_watchers=2).json()
        sid = created["id"]
        cred = self._ticket_cred(created)
        with self.client.websocket_connect(f"/api/v1/stream/sessions/{sid}/signal") as pub_ws:
            pub_ws.send_json(_hello("publisher", created["publisher_token"]))
            pub_ws.receive_json()
            with self.client.websocket_connect(f"/api/v1/stream/sessions/{sid}/signal") as w_ws:
                w_ws.send_json(_hello("watcher", cred))
                w_ws.receive_json()
                joined = pub_ws.receive_json()
                watcher_id = joined["payload"]["watcher_id"]

                # Valid move with spoofed from/to and extra author field -> stripped and server from.
                spoofed = _move(x=-1.0, y=1.0, seq=42)
                spoofed["from"] = "other_watcher"
                spoofed["to"] = "other_watcher"
                spoofed["args"]["build"] = True
                w_ws.send_json({"v": 1, "type": "control", "payload": spoofed})
                delivered = pub_ws.receive_json()
                self.assertEqual(delivered["type"], "control")
                self.assertEqual(delivered["payload"]["from"], watcher_id)
                self.assertEqual(delivered["payload"]["seq"], 42)
                self.assertEqual(delivered["payload"]["args"], {
                    "x": -1.0, "y": 1.0, "run": False, "fly": False, "stand_up": False
                })

                # All Creator / dangerous commands and invalid ranges rejected, never relayed.
                bad_cases = [
                    ({"command": c, "args": {}}, "control_type_denied")
                    for c in ("build", "upload", "delete", "publish", "rezz", "create_primitive", "link", "unlink", "buy")
                ] + [
                    (_move(x=1.01), "invalid_control"),
                    (_move(x=True), "invalid_control"),
                    ({"command": "camera", "args": {"delta_yaw": 1.2, "delta_pitch": 0, "delta_zoom": 0, "toggle_mouselook": False}}, "invalid_control"),
                    ({"command": "tap_pick", "args": {"u": -0.1, "v": 0.5}}, "invalid_control"),
                    ({"command": "object_action", "args": {"object_id": "abc-1", "action": "pay"}}, "control_action_denied"),
                    ({"command": "object_action", "args": {"object_id": "bad id!", "action": "touch"}}, "invalid_control"),
                    ({"command": "send_chat", "args": {"channel": "0", "target_id": "", "text": "hello\r\n/chat"}}, "invalid_control"),
                    ({"command": "send_chat", "args": {"channel": "0", "target_id": "", "text": "   "}}, "invalid_control"),
                    ({"command": "send_chat", "args": {"channel": "/42 inject", "target_id": "", "text": "hi"}}, "invalid_control"),
                    ({"command": "toggle_inrealm", "args": {"enabled": 1}}, "invalid_control"),
                ]
                for bad_payload, expected_code in bad_cases:
                    w_ws.send_json({"v": 1, "type": "control", "payload": bad_payload})
                    err = w_ws.receive_json()
                    self.assertEqual(err["type"], "error", bad_payload)
                    self.assertEqual(err["payload"]["code"], expected_code, bad_payload)

                # Legitimate touch/sit/chat/toggle all pass.
                valid_rest = [
                    {"command": "object_action", "args": {"object_id": "12345678-1234-1234-1234-123456789012", "action": "sit"}},
                    {"command": "send_chat", "args": {"channel": "42", "target_id": "", "text": "hello world"}},
                    {"command": "toggle_inrealm", "args": {"enabled": True}},
                ]
                for good in valid_rest:
                    w_ws.send_json({"v": 1, "type": "control", "payload": good})
                    frame = pub_ws.receive_json()
                    self.assertEqual(frame["type"], "control")
                    self.assertEqual(frame["payload"]["command"], good["command"])

    def test_live_disable_and_watcher_rate_limit_over_websocket(self) -> None:
        created = self._create_session(allow_control=True).json()
        sid = created["id"]
        cred = self._ticket_cred(created)
        hub = router_sig.signaling_hub
        hub._control_burst = 3.0
        hub._control_rate = 1.0
        with self.client.websocket_connect(f"/api/v1/stream/sessions/{sid}/signal") as pub_ws:
            pub_ws.send_json(_hello("publisher", created["publisher_token"]))
            pub_ws.receive_json()
            with self.client.websocket_connect(f"/api/v1/stream/sessions/{sid}/signal") as w_ws:
                w_ws.send_json(_hello("watcher", cred))
                w_ws.receive_json()
                pub_ws.receive_json()

                w_conn = list(hub._channels[sid].watchers.values())[0]
                w_conn.control_tokens = 3.0
                for i in range(8):
                    w_ws.send_json({"v": 1, "type": "control", "payload": _move(x=0.1 * (i % 5))})
                for _ in range(3):
                    self.assertEqual(pub_ws.receive_json()["type"], "control")
                for _ in range(5):
                    err = w_ws.receive_json()
                    self.assertEqual(err["type"], "error")
                    self.assertEqual(err["payload"]["code"], "control_rate_limited")
                w_ws.send_json({"v": 1, "type": "ping", "payload": {}})
                self.assertEqual(w_ws.receive_json()["type"], "pong")

                w_id = w_conn.client_id
                pub_ws.send_json({"v": 1, "type": "control_event", "payload": {
                    "to": w_id, "event_type": "control_ack", "data": {"command": "move", "ok": True}
                }})
                evt = w_ws.receive_json()
                self.assertEqual(evt["type"], "control_event")
                self.assertEqual(evt["payload"], {"event_type": "control_ack", "data": {"command": "move", "ok": True}})

                off = self.client.patch(f"/api/v1/stream/sessions/{sid}/control", headers=self.owner_a, json={"allow_control": False})
                self.assertEqual(off.status_code, 200)
                self.assertEqual(w_ws.receive_json()["type"], "control_state")
                w_ws.send_json({"v": 1, "type": "control", "payload": _move()})
                self.assertEqual(w_ws.receive_json()["payload"]["code"], "control_disabled")

if __name__ == "__main__":
    unittest.main()
