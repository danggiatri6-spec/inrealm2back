from __future__ import annotations

import unittest

from app.config import _validate_production_turn


class ProductionTurnValidationTests(unittest.TestCase):
    def test_stun_only_is_rejected(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "authenticated TURN/TURNS"):
            _validate_production_turn([{"urls": ["stun:stun.example.net:3478"]}])

    def test_turn_without_credentials_is_rejected(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "authenticated TURN/TURNS"):
            _validate_production_turn([{"urls": ["turn:turn.example.net:3478?transport=udp"]}])

    def test_authenticated_turn_is_accepted(self) -> None:
        _validate_production_turn([{
            "urls": [
                "turn:turn.example.net:3478?transport=udp",
                "turns:turn.example.net:5349?transport=tcp",
            ],
            "username": "inrealm-test-user",
            "credential": "inrealm-test-credential",
        }])


if __name__ == "__main__":
    unittest.main()
