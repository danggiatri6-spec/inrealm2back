from __future__ import annotations

import json
import unittest

from app.services.stream_signaling import Connection, SignalingError, SignalingHub, _Channel


class FakeSocket:
    def __init__(self):
        self.messages = []

    async def send_text(self, message):
        self.messages.append(message)


class MobileStreamModeRelayTests(unittest.IsolatedAsyncioTestCase):
    async def test_nearby_chat_does_not_require_avatar_control_permission(self):
        hub = SignalingHub()
        publisher_socket = FakeSocket()
        publisher = Connection(
            ws=publisher_socket, role="publisher",
            session_id="session-1", client_id="publisher",
        )
        watcher = Connection(
            ws=FakeSocket(), role="watcher",
            session_id="session-1", client_id="watcher-1",
            allow_control=False,
        )
        hub._channels["session-1"] = _Channel(
            publisher=publisher,
            watchers={"watcher-1": watcher},
            allow_control=False,
        )

        await hub.relay_from_watcher(watcher, "control", {
            "command": "send_chat",
            "args": {"channel": "local", "target_id": "", "text": "Hello"},
            "seq": 1,
        })
        self.assertEqual(len(publisher_socket.messages), 1)
        forwarded = json.loads(publisher_socket.messages[0])
        self.assertEqual(forwarded["payload"]["command"], "send_chat")
        self.assertEqual(forwarded["payload"]["args"]["text"], "Hello")

    async def test_avatar_movement_still_requires_explicit_control_permission(self):
        hub = SignalingHub()
        publisher = Connection(
            ws=FakeSocket(), role="publisher",
            session_id="session-2", client_id="publisher",
        )
        watcher = Connection(
            ws=FakeSocket(), role="watcher",
            session_id="session-2", client_id="watcher-2",
            allow_control=False,
        )
        hub._channels["session-2"] = _Channel(
            publisher=publisher,
            watchers={"watcher-2": watcher},
            allow_control=False,
        )
        with self.assertRaises(SignalingError) as error:
            await hub.relay_from_watcher(watcher, "control", {
                "command": "move",
                "args": {"x": 0.0, "y": 1.0, "run": False, "fly": False, "stand_up": False},
                "seq": 1,
            })
        self.assertEqual(error.exception.code, "control_disabled")

    def test_watcher_mode_is_validated_and_forwarded(self) -> None:
        self.assertEqual(
            SignalingHub._watcher_out("set_mode", "watcher-1", {"mode": "voice_only"}),
            {"from": "watcher-1", "mode": "voice_only"},
        )
        self.assertEqual(
            SignalingHub._watcher_out("set_mode", "watcher-1", {"mode": "text_only"}),
            {"from": "watcher-1", "mode": "text_only"},
        )
        self.assertEqual(
            SignalingHub._watcher_out("set_mode", "watcher-1", {"mode": "video"}),
            {"from": "watcher-1", "mode": "video"},
        )

    def test_watcher_mode_rejects_unknown_values(self) -> None:
        with self.assertRaises(SignalingError):
            SignalingHub._watcher_out("set_mode", "watcher-1", {"mode": "paused_forever"})

    def test_publisher_mode_and_viewport_acknowledgements_are_relayable(self) -> None:
        self.assertEqual(
            SignalingHub._publisher_out(
                "set_mode_result",
                {"to": "watcher-1", "mode": "voice_only", "applied": True},
            ),
            {"to": "watcher-1", "mode": "voice_only", "applied": True},
        )
        self.assertEqual(
            SignalingHub._publisher_out(
                "set_viewport_result",
                {"to": "watcher-1", "width": 720, "height": 1280, "applied": True},
            ),
            {"to": "watcher-1", "width": 720, "height": 1280, "applied": True},
        )
        self.assertEqual(
            SignalingHub._publisher_out(
                "set_viewport_result",
                {"to": "watcher-1", "width": 320, "height": 180, "applied": True},
            ),
            {"to": "watcher-1", "width": 320, "height": 180, "applied": True},
        )
        with self.assertRaises(SignalingError):
            SignalingHub._publisher_out(
                "set_mode_result",
                {"to": "watcher-1", "mode": "unknown", "applied": True},
            )

    def test_legacy_inrealm_mode_toggle_is_not_a_mobile_command(self) -> None:
        with self.assertRaises(SignalingError):
            SignalingHub._validate_control({
                "command": "toggle_inrealm",
                "args": {},
                "seq": 1,
            })

    def test_mobile_chat_command_is_sanitized_for_local_nearby_chat(self) -> None:
        command, args, seq = SignalingHub._validate_control({
            "command": "send_chat",
            "args": {"channel": "local", "target_id": "", "text": "Hello from mobile"},
            "seq": 7,
        })
        self.assertEqual(command, "send_chat")
        self.assertEqual(args, {"channel": "local", "target_id": "", "text": "Hello from mobile"})
        self.assertEqual(seq, 7)

    def test_media_capabilities_event_is_relayable_to_watchers(self) -> None:
        event = {"event_type": "media_capabilities", "data": {"audio_downlink": True, "audio_uplink": True}}
        self.assertEqual(SignalingHub._publisher_out("control_event", event), event)

    def test_chat_event_is_relayable_to_watchers(self) -> None:
        event = {"event_type": "chat_event", "data": {"sender_name": "Resident", "text": "Hello"}}
        self.assertEqual(SignalingHub._publisher_out("control_event", event), event)
        with self.assertRaises(SignalingError):
            SignalingHub._publisher_out("control_event", {"event_type": "chat_event", "data": "not-an-object"})

    def test_watcher_viewport_requires_even_bounded_dimensions(self) -> None:
        self.assertEqual(
            SignalingHub._watcher_out("set_viewport", "watcher-1", {"width": 720, "height": 1280}),
            {"from": "watcher-1", "width": 720, "height": 1280},
        )
        self.assertEqual(
            SignalingHub._watcher_out("set_viewport", "watcher-1", {"width": 1280, "height": 720}),
            {"from": "watcher-1", "width": 1280, "height": 720},
        )
        self.assertEqual(
            SignalingHub._watcher_out("set_viewport", "watcher-1", {"width": 320, "height": 180}),
            {"from": "watcher-1", "width": 320, "height": 180},
        )
        for invalid in (
            {"width": True, "height": 720},
            {"width": 721, "height": 1280},
            {"width": 200, "height": 1280},
            {"width": 320, "height": 178},
            {"width": 320, "height": 181},
            {"width": 1922, "height": 720},
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaises(SignalingError):
                    SignalingHub._watcher_out("set_viewport", "watcher-1", invalid)


if __name__ == "__main__":
    unittest.main()
