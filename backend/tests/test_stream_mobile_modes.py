from __future__ import annotations

import unittest

from app.services.stream_signaling import (
    MOBILE_CHAT_COMMANDS,
    MOBILE_CONTROL_COMMANDS,
    MOBILE_CONTROL_EVENTS,
    PUBLISHER_RELAY_TYPES,
    QUALITY_PRESETS,
    SignalingError,
    SignalingHub,
    WATCHER_RELAY_TYPES,
)


class MobileStreamModeRelayTests(unittest.TestCase):
    def test_view_modes_are_allowed_watcher_messages(self) -> None:
        self.assertIn("set_mode", WATCHER_RELAY_TYPES)
        self.assertIn("set_viewport", WATCHER_RELAY_TYPES)
        self.assertIn("portrait480p24", QUALITY_PRESETS)
        self.assertIn("portrait720p30", QUALITY_PRESETS)

    def test_nearby_chat_is_separate_from_touch_control_permission(self) -> None:
        self.assertIn("send_chat", MOBILE_CHAT_COMMANDS)

    def test_audio_capability_event_is_relayable_to_watcher(self) -> None:
        self.assertIn("media_capabilities", MOBILE_CONTROL_EVENTS)

    def test_set_mode_accepts_video_voice_and_text_modes(self) -> None:
        for mode in ("video", "voice_only", "text_only"):
            with self.subTest(mode=mode):
                self.assertEqual(
                    SignalingHub._watcher_out("set_mode", "watcher-1", {"mode": mode}),
                    {"from": "watcher-1", "mode": mode},
                )

    def test_mode_and_viewport_results_are_relayable(self) -> None:
        self.assertIn("set_mode_result", PUBLISHER_RELAY_TYPES)
        self.assertIn("set_viewport_result", PUBLISHER_RELAY_TYPES)
        self.assertEqual(
            SignalingHub._publisher_out("set_mode_result", {"mode": "text_only", "applied": True}),
            {"mode": "text_only", "applied": True},
        )
        self.assertEqual(
            SignalingHub._publisher_out(
                "set_viewport_result",
                {"width": 720, "height": 1280, "applied": True, "native_viewer_queued": True},
            ),
            {"width": 720, "height": 1280, "applied": True, "native_viewer_queued": True},
        )
        self.assertEqual(
            SignalingHub._publisher_out(
                "set_viewport_result",
                {"width": 320, "height": 180, "applied": True},
            ),
            {"width": 320, "height": 180, "applied": True, "native_viewer_queued": False},
        )
        with self.assertRaises(SignalingError) as raised:
            SignalingHub._publisher_out(
                "set_viewport_result",
                {"width": 320, "height": 178, "applied": True},
            )
        self.assertEqual(raised.exception.code, "invalid_viewport")

    def test_viewport_accepts_minimum_phone_portrait_height(self) -> None:
        self.assertEqual(
            SignalingHub._watcher_out("set_viewport", "watcher-1", {"width": 320, "height": 180}),
            {"from": "watcher-1", "width": 320, "height": 180},
        )

    def test_mobile_control_allowlist_excludes_inrealm_mode_toggle(self) -> None:
        self.assertNotIn("toggle_inrealm", MOBILE_CONTROL_COMMANDS)
        with self.assertRaises(SignalingError) as raised:
            SignalingHub._validate_control({
                "command": "toggle_inrealm", "args": {"enabled": True},
            })
        self.assertEqual(raised.exception.code, "control_type_denied")

    def test_set_mode_rejects_unknown_and_non_string_modes(self) -> None:
        for mode in ("chat_only", {"unexpected": "object"}, ["video"]):
            with self.subTest(mode=mode):
                with self.assertRaises(SignalingError) as raised:
                    SignalingHub._watcher_out("set_mode", "watcher-1", {"mode": mode})
                self.assertEqual(raised.exception.code, "invalid_stream_mode")

    def test_viewport_requires_even_bounded_dimensions(self) -> None:
        self.assertEqual(
            SignalingHub._watcher_out("set_viewport", "watcher-1", {"width": 720, "height": 1280}),
            {"from": "watcher-1", "width": 720, "height": 1280},
        )
        self.assertEqual(
            SignalingHub._watcher_out("set_viewport", "watcher-1", {"width": 320, "height": 180}),
            {"from": "watcher-1", "width": 320, "height": 180},
        )
        for payload in (
            {"width": 721, "height": 1280},
            {"width": True, "height": 1280},
            {"width": 4000, "height": 1280},
            {"width": 720, "height": 178},
            {"width": 720, "height": 100},
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(SignalingError) as raised:
                    SignalingHub._watcher_out("set_viewport", "watcher-1", payload)
                self.assertEqual(raised.exception.code, "invalid_viewport")


if __name__ == "__main__":
    unittest.main()
