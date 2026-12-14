from __future__ import annotations

import unittest
from unittest.mock import patch

from backend.app import database


class DatabasePoolConfigurationTests(unittest.TestCase):
    def test_postgresql_pool_is_explicit_and_bounded(self) -> None:
        with (
            patch.object(database, "DB_POOL_SIZE", 4),
            patch.object(database, "DB_MAX_OVERFLOW", 2),
            patch.object(database, "DB_POOL_TIMEOUT", 12.5),
            patch.object(database, "DB_POOL_RECYCLE", 900),
        ):
            options = database.build_engine_options("postgresql+psycopg://user:pass@db/app")
        self.assertEqual(options["pool_size"], 4)
        self.assertEqual(options["max_overflow"], 2)
        self.assertEqual(options["pool_timeout"], 12.5)
        self.assertEqual(options["pool_recycle"], 900)
        self.assertTrue(options["pool_pre_ping"])

    def test_sqlite_keeps_dialect_pool_defaults(self) -> None:
        options = database.build_engine_options("sqlite:///test.db")
        self.assertEqual(options["connect_args"], {"check_same_thread": False})
        self.assertNotIn("pool_size", options)
        self.assertNotIn("max_overflow", options)


if __name__ == "__main__":
    unittest.main()
