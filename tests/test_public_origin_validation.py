from __future__ import annotations

import unittest

from backend.app.config import _require_https_cors_origin, _require_https_origin


class PublicOriginValidationTests(unittest.TestCase):
    def test_accepts_bare_https_origins(self) -> None:
        _require_https_origin("https://api.example.com", "INREALM_PUBLIC_BASE_URL")
        _require_https_origin("https://viewer.example.com:8443/", "INREALM_VIEWER_BASE_URL")
        _require_https_cors_origin("https://viewer.example.com")
        _require_https_cors_origin("https://viewer.example.com:8443")

    def test_rejects_non_origin_public_urls(self) -> None:
        invalid = (
            "http://api.example.com",
            "https://user:secret@api.example.com",
            "https://api.example.com/api",
            "https://api.example.com?tenant=one",
            "https://api.example.com#fragment",
            "https://api.example.com:99999",
            "https:///missing-host",
        )
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises(RuntimeError):
                    _require_https_origin(value, "INREALM_PUBLIC_BASE_URL")

    def test_rejects_non_origin_cors_values(self) -> None:
        invalid = (
            "http://viewer.example.com",
            "https://user:secret@viewer.example.com",
            "https://viewer.example.com/",
            "https://viewer.example.com/path",
            "https://viewer.example.com?x=1",
            "https://viewer.example.com#fragment",
            "https://viewer.example.com:99999",
        )
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises(RuntimeError):
                    _require_https_cors_origin(value)


if __name__ == "__main__":
    unittest.main()
