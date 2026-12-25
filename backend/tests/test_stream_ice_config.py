from __future__ import annotations

import base64
import hashlib
import hmac
import unittest
from datetime import datetime, timezone

from app.config import _validate_production_turn
from app.routers.streams import _build_view_ice_servers


class ProductionTurnValidationTests(unittest.TestCase):
    def test_stun_only_is_rejected(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "authenticated TURN/TURNS"):
            _validate_production_turn([{"urls": ["stun:stun.example.net:3478"]}])

    def test_turn_url_is_accepted_without_static_credentials(self) -> None:
        # Production credentials are minted per viewer ticket from the shared secret.
        _validate_production_turn([{"urls": ["turn:turn.example.net:3478?transport=udp"]}])

    def test_viewer_turn_credentials_are_short_lived_coturn_rest_credentials(self) -> None:
        expires = datetime(2026, 12, 25, 13, 0, tzinfo=timezone.utc)
        secret = "test-coturn-shared-secret"
        servers = [
            {"urls": ["stun:stun.example.net:3478"]},
            {"urls": ["turn:turn.example.net:3478?transport=udp", "turns:turn.example.net:5349"]},
        ]
        result = _build_view_ice_servers(servers, "ss_test123", expires, secret)
        self.assertNotIn("username", result[0])
        self.assertNotIn("credential", result[0])
        username = result[1]["username"]
        self.assertTrue(username.startswith(f"{int(expires.timestamp())}:ss_test123:ice_"))
        expected = base64.b64encode(
            hmac.new(secret.encode(), username.encode(), hashlib.sha1).digest()
        ).decode("ascii")
        self.assertEqual(result[1]["credential"], expected)


if __name__ == "__main__":
    unittest.main()
