"""Unit tests for SL chat anchor height listener command parsing & authorization."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.routers.sl import _is_speaker_authorized, parse_anchor_command


class TestAnchorCommand(unittest.TestCase):
    def test_parse_relative_english_and_chinese(self) -> None:
        self.assertEqual(parse_anchor_command("/inrealm up 2"), ("relative", 2.0))
        self.assertEqual(parse_anchor_command("up 1.5"), ("relative", 1.5))
        self.assertEqual(parse_anchor_command("升高 3"), ("relative", 3.0))
        self.assertEqual(parse_anchor_command("+0.5"), ("relative", 0.5))
        self.assertEqual(parse_anchor_command("/inrealm down 2.5"), ("relative", -2.5))
        self.assertEqual(parse_anchor_command("降低 1"), ("relative", -1.0))
        self.assertEqual(parse_anchor_command("-1.25"), ("relative", -1.25))

    def test_parse_absolute_height(self) -> None:
        self.assertEqual(parse_anchor_command("/inrealm z 52"), ("absolute", 52.0))
        self.assertEqual(parse_anchor_command("height 49.5"), ("absolute", 49.5))
        self.assertEqual(parse_anchor_command("高度 51"), ("absolute", 51.0))
        self.assertEqual(parse_anchor_command("set -3.5"), ("absolute", -3.5))

    def test_parse_rejects_invalid_message(self) -> None:
        with self.assertRaises(ValueError):
            parse_anchor_command("hello world")
        with self.assertRaises(ValueError):
            parse_anchor_command("/inrealm jump")

    def test_speaker_allowlist(self) -> None:
        prev = os.environ.get("INREALM_EDITOR_AVATAR_UUIDS")
        try:
            os.environ["INREALM_EDITOR_AVATAR_UUIDS"] = "0524ce55-3a9f-4c45-b506-a66166d799f8, 11111111-2222-3333-4444-555555555555"
            self.assertTrue(_is_speaker_authorized("0524ce55-3a9f-4c45-b506-a66166d799f8"))
            self.assertTrue(_is_speaker_authorized("0524CE55-3A9F-4C45-B506-A66166D799F8"))
            self.assertFalse(_is_speaker_authorized("99999999-9999-9999-9999-999999999999"))
        finally:
            if prev is None:
                os.environ.pop("INREALM_EDITOR_AVATAR_UUIDS", None)
            else:
                os.environ["INREALM_EDITOR_AVATAR_UUIDS"] = prev


if __name__ == "__main__":
    unittest.main()
