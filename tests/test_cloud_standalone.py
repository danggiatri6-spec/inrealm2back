from __future__ import annotations

import unittest

from fastapi.testclient import TestClient

from backend.app.main import app


class StandaloneCloudStartupTests(unittest.TestCase):
    def test_cloud_api_starts_and_exposes_only_api_surface(self) -> None:
        with TestClient(app) as client:
            root = client.get("/")
            self.assertEqual(root.status_code, 200)
            self.assertEqual(root.json()["name"], "InRealm2 Cloud API")
            self.assertEqual(root.json()["viewer"], "separately hosted client")

            live = client.get("/api/health/live")
            self.assertEqual(live.status_code, 200)
            self.assertEqual(live.json()["service"], "inrealm2-cloud")

            preflight = client.options(
                "/api/v1/preview/test-ticket",
                headers={
                    "Origin": "http://localhost:3000",
                    "Access-Control-Request-Method": "GET",
                    "Access-Control-Request-Headers": "content-type",
                },
            )
            self.assertEqual(preflight.status_code, 200)
            self.assertEqual(
                preflight.headers.get("access-control-allow-origin"),
                "http://localhost:3000",
            )
            self.assertIn("GET", preflight.headers.get("access-control-allow-methods", ""))
            self.assertIn("content-type", preflight.headers.get("access-control-allow-headers", "").lower())
            self.assertNotIn("access-control-allow-credentials", preflight.headers)

            schema = client.get("/openapi.json")
            self.assertEqual(schema.status_code, 200)
            paths = schema.json()["paths"]
            self.assertIn("/api/v1/scenes", paths)
            self.assertIn("/api/v1/preview/{ticket}", paths)
            self.assertNotIn("/owner/", paths)
            self.assertNotIn("/viewer/", paths)


if __name__ == "__main__":
    unittest.main()
