"""Apply the Alembic migration chain to a fresh SQLite database."""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class StreamMigrationTests(unittest.TestCase):
    def _alembic(self, database_url: str, *args: str) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["INREALM_DATABASE_URL"] = database_url
        env["INREALM_ENV"] = "test"
        env.pop("INREALM_REDIS_URL", None)
        return subprocess.run(
            [sys.executable, "-m", "alembic", *args],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )

    def test_upgrade_head_creates_stream_tables_and_downgrade_removes_them(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "migration.db"
            url = f"sqlite:///{db_path}"
            upgraded = self._alembic(url, "upgrade", "head")
            self.assertEqual(upgraded.returncode, 0, upgraded.stderr)

            connection = sqlite3.connect(db_path)
            try:
                tables = {
                    row[0]
                    for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
                }
                for table in ("stream_sessions", "stream_view_tickets", "stream_view_credentials"):
                    self.assertIn(table, tables)
                self.assertIn("viewer_sessions", tables)
                self.assertNotIn("inrealm_sl_request_nonces", tables)
                version = connection.execute("SELECT version_num FROM alembic_version").fetchone()[0]
                self.assertEqual(version, "0013_viewer_sessions")
                session_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(stream_sessions)")
                }
                self.assertTrue(
                    {"publisher_token_hash", "status", "max_watchers", "expires_at", "viewers_revoked_at", "allow_control"}
                    <= session_columns
                )
            finally:
                connection.close()

            downgraded = self._alembic(url, "downgrade", "0010_inrealm_parcel_access")
            self.assertEqual(downgraded.returncode, 0, downgraded.stderr)
            connection = sqlite3.connect(db_path)
            try:
                tables = {
                    row[0]
                    for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
                }
                for table in ("stream_sessions", "stream_view_tickets", "stream_view_credentials", "viewer_sessions"):
                    self.assertNotIn(table, tables)
            finally:
                connection.close()


if __name__ == "__main__":
    unittest.main()
