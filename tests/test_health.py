from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from fastapi import HTTPException

from backend.app import main


class HealthCheckTests(unittest.TestCase):
    def test_liveness_does_not_depend_on_backing_services(self) -> None:
        self.assertEqual(main.health_live()["status"], "ok")

    def test_readiness_checks_database(self) -> None:
        connection = MagicMock()
        manager = MagicMock()
        manager.__enter__.return_value = connection
        with patch.object(main.engine, "connect", return_value=manager), patch.object(
            main, "REDIS_URL", ""
        ):
            result = main.health_ready()
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["checks"]["database"], "ok")
        self.assertEqual(result["checks"]["redis"], "not_configured")

    def test_readiness_fails_when_database_is_unavailable(self) -> None:
        with patch.object(main.engine, "connect", side_effect=RuntimeError("db down")):
            with self.assertRaises(HTTPException) as ctx:
                main.health_ready()
        self.assertEqual(ctx.exception.status_code, 503)

    def test_readiness_fails_when_configured_redis_is_unavailable(self) -> None:
        client = MagicMock()
        client.ping.side_effect = RuntimeError("redis down")
        with patch.object(main.engine, "connect"), patch.object(
            main, "REDIS_URL", "rediss://redis.example"
        ), patch.object(main, "_get_redis", return_value=client):
            with self.assertRaises(HTTPException) as ctx:
                main.health_ready()
        self.assertEqual(ctx.exception.status_code, 503)


if __name__ == "__main__":
    unittest.main()
