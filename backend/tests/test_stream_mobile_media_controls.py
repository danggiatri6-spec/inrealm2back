from __future__ import annotations

import unittest

from app.services.stream_signaling import SignalingError, SignalingHub


class MobileStreamModeRelayTests(unittest.TestCase):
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
        with self.assertRaises(SignalingError):
            SignalingHub._publisher_out(
                "set_mode_result",
                {"to": "watcher-1", "mode": "unknown", "applied": True},
            )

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
        event = {"event_type": "media_capabilities", "data": {"audio_downlink": False}}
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
        for invalid in (
            {"width": True, "height": 720},
            {"width": 721, "height": 1280},
            {"width": 200, "height": 1280},
            {"width": 1922, "height": 720},
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaises(SignalingError):
                    SignalingHub._watcher_out("set_viewport", "watcher-1", invalid)


if __name__ == "__main__":
    unittest.main()
