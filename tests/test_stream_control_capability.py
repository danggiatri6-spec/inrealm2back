"""Opt-in mobile control session capability and live enable/disable."""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_stream_gateway import StreamGatewayTestCase, _hello

ROOT = Path(__file__).resolve().parents[1]


class StreamControlCapabilityTests(StreamGatewayTestCase):
    def test_control_defaults_off_and_redeem_reports_capability(self) -> None:
        created = self._create_session().json()
        self.assertFalse(created["allow_control"])
        sid = created["id"]
        ticket = self.client.post(
            f"/api/v1/stream/sessions/{sid}/view-tickets",
            headers={"X-InRealm-Stream-Publisher": created["publisher_token"]},
        )
        self.assertEqual(ticket.status_code, 201, ticket.text)
        redeem = self.client.post(f"/api/v1/stream/tickets/{ticket.json()['ticket']}/redeem")
        self.assertEqual(redeem.status_code, 200, redeem.text)
        self.assertFalse(redeem.json()["allow_control"])

    def test_create_with_allow_control_and_owner_or_publisher_toggle(self) -> None:
        created = self._create_session(allow_control=True).json()
        self.assertTrue(created["allow_control"])
        sid = created["id"]

        # Unauthenticated and non-owner callers cannot toggle.
        denied = self.client.patch(f"/api/v1/stream/sessions/{sid}/control", json={"allow_control": False})
        self.assertEqual(denied.status_code, 401)
        stranger = self.client.patch(
            f"/api/v1/stream/sessions/{sid}/control", headers=self.owner_b, json={"allow_control": False}
        )
        self.assertEqual(stranger.status_code, 404)

        # Connected watcher receives control_state when publisher toggles off.
        with self.client.websocket_connect(f"/api/v1/stream/sessions/{sid}/signal") as pub_ws:
            pub_ws.send_json(_hello("publisher", created["publisher_token"]))
            self.assertEqual(pub_ws.receive_json()["type"], "hello_ok")
            ticket = self.client.post(
                f"/api/v1/stream/sessions/{sid}/view-tickets",
                headers={"X-InRealm-Stream-Publisher": created["publisher_token"]},
            ).json()["ticket"]
            cred = self.client.post(f"/api/v1/stream/tickets/{ticket}/redeem").json()["view_credential"]
            with self.client.websocket_connect(f"/api/v1/stream/sessions/{sid}/signal") as w_ws:
                w_ws.send_json(_hello("watcher", cred))
                self.assertTrue(w_ws.receive_json()["payload"]["allow_control"])
                self.assertIsNotNone(pub_ws.receive_json())  # watcher_joined

                off = self.client.patch(
                    f"/api/v1/stream/sessions/{sid}/control",
                    headers={"X-InRealm-Stream-Publisher": created["publisher_token"]},
                    json={"allow_control": False},
                )
                self.assertEqual(off.status_code, 200, off.text)
                self.assertFalse(off.json()["allow_control"])
                self.assertEqual(w_ws.receive_json(), {"v": 1, "type": "control_state", "payload": {"allow_control": False}})
                hub = self._hub()
                ch = hub._channels[sid]
                self.assertFalse(ch.allow_control)
                self.assertTrue(all(not c.allow_control for c in ch.watchers.values()))

                on = self.client.patch(
                    f"/api/v1/stream/sessions/{sid}/control",
                    headers=self.owner_a, json={"allow_control": True},
                )
                self.assertEqual(on.status_code, 200)
                self.assertTrue(on.json()["allow_control"])
                self.assertEqual(w_ws.receive_json()["payload"]["allow_control"], True)
                self.assertTrue(all(c.allow_control for c in ch.watchers.values()))

    def _hub(self):
        from backend.app.services.stream_signaling import signaling_hub
        # _create_session hub is patched in StreamGatewayTestCase.setUp via routers.streams.sig.signaling_hub
        from backend.app.routers.streams import sig
        return sig.signaling_hub

    def test_alembic_upgrade_from_0011_adds_allow_control_default_false(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "m.db"
            url = f"sqlite:///{db_path}"
            env = dict(os.environ, INREALM_DATABASE_URL=url, INREALM_ENV="test")
            env.pop("INREALM_REDIS_URL", None)
            up11 = subprocess.run(
                [sys.executable, "-m", "alembic", "upgrade", "0011_stream_sessions"],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(up11.returncode, 0, up11.stderr)
            conn = sqlite3.connect(db_path)
            conn.execute(
                "INSERT INTO stream_sessions (id, owner_id, publisher_token_hash, status, quality_preset, "
                "max_watchers, created_at, expires_at) VALUES ('ss_legacy', 'o1', 'hash1', 'pending', '480p24', "
                "1, '2026-01-01T00:00:00', '2026-01-02T00:00:00')"
            )
            conn.commit()
            conn.close()
            up_head = subprocess.run(
                [sys.executable, "-m", "alembic", "upgrade", "head"],
                cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
            )
            self.assertEqual(up_head.returncode, 0, up_head.stderr)
            conn = sqlite3.connect(db_path)
            self.assertEqual(conn.execute("SELECT allow_control FROM stream_sessions WHERE id='ss_legacy'").fetchone()[0], 0)
            conn.close()


if __name__ == "__main__":
    unittest.main()
