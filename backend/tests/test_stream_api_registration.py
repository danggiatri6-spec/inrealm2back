from __future__ import annotations

import unittest

from app.main import app


class StreamApiRegistrationTests(unittest.TestCase):
    def test_stream_routes_are_registered_in_openapi(self) -> None:
        schema = app.openapi()
        paths = schema["paths"]

        self.assertIn("/api/v1/stream/sessions", paths)
        self.assertIn("/api/v1/stream/sessions/{session_id}", paths)
        self.assertIn("/api/v1/stream/tickets/{ticket}/redeem", paths)
        self.assertIn("/api/v1/public/region-scenes", paths)
        self.assertIn("/api/v1/inrealm/scenes/{scene_id}/placement", paths)

    def test_publisher_token_is_documented_as_a_header_security_scheme(self) -> None:
        schema = app.openapi()
        scheme = schema["components"]["securitySchemes"]["StreamPublisherToken"]

        self.assertEqual(scheme["type"], "apiKey")
        self.assertEqual(scheme["in"], "header")
        self.assertEqual(scheme["name"], "X-InRealm-Stream-Publisher")

    def test_publisher_header_is_allowed_by_cors(self) -> None:
        cors = next(m for m in app.user_middleware if m.cls.__name__ == "CORSMiddleware")
        allowed = cors.kwargs["allow_headers"]

        self.assertIn("X-InRealm-Stream-Publisher", allowed)


if __name__ == "__main__":
    unittest.main()
