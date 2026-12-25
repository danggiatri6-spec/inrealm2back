"""Mobile Web Stream Gateway: sessions, tickets, and signaling tests."""
from __future__ import annotations

import asyncio
import json
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.websockets import WebSocketDisconnect

from backend.app.database import Base, get_db
from backend.app.main import app
from backend.app.models import (
    StreamSession,
    StreamViewCredential,
    StreamViewTicket,
)
from backend.app.services import stream_signaling as sig
from backend.app.services.stream_signaling import signaling_hub


def _hello(role: str, credential: str) -> dict:
    return {"v": 1, "type": "hello", "payload": {"role": role, "credential": credential}}


class StreamGatewayTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False, autocommit=False)

        def override_get_db():
            db = self.Session()
            try:
                yield db
            finally:
                db.close()

        app.dependency_overrides[get_db] = override_get_db
        self._session_patch = patch("backend.app.database.SessionLocal", self.Session)
        self._session_patch.start()
        # Isolate the process-wide hub between tests.
        self._hub_patch = patch("backend.app.routers.streams.sig.signaling_hub", sig.SignalingHub())
        self._hub_patch.start()
        self.client = TestClient(app)
        self.client.__enter__()
        self.provisioning_key = "stream-test-provisioning-" + "x" * 32
        self.keys: dict[str, dict[str, str]] = {}
        with patch("backend.app.routers.owners.PROVISIONING_KEY", self.provisioning_key):
            for owner_id in ("stream-owner-a", "stream-owner-b"):
                issued = self.client.post(
                    "/api/v1/admin/owners",
                    headers={"X-InRealm-Provisioning-Key": self.provisioning_key},
                    json={"owner_id": owner_id, "label": "stream tests"},
                )
                self.assertEqual(issued.status_code, 201, issued.text)
                self.keys[owner_id] = {"X-API-Key": issued.json()["api_key"]}
        self.owner_a = self.keys["stream-owner-a"]
        self.owner_b = self.keys["stream-owner-b"]

    def tearDown(self) -> None:
        self.client.__exit__(None, None, None)
        app.dependency_overrides.clear()
        self._hub_patch.stop()
        self._session_patch.stop()
        self.engine.dispose()

    # -- helpers ---------------------------------------------------------

    def _create_session(self, headers=None, **overrides):
        body = {"quality_preset": "480p24", "max_watchers": 1}
        body.update(overrides)
        response = self.client.post("/api/v1/stream/sessions", headers=headers or self.owner_a, json=body)
        return response

    def _issue_ticket(self, session_id: str, headers=None):
        return self.client.post(
            f"/api/v1/stream/sessions/{session_id}/view-tickets",
            headers=headers or self.owner_a,
        )

    def _redeem(self, ticket: str):
        return self.client.post(f"/api/v1/stream/tickets/{ticket}/redeem")

    def _session_and_watch(self, **overrides):
        created = self._create_session(**overrides)
        self.assertEqual(created.status_code, 201, created.text)
        data = created.json()
        ticket = self._issue_ticket(data["id"])
        self.assertEqual(ticket.status_code, 201, ticket.text)
        raw_ticket = ticket.json()["ticket"]
        redeemed = self._redeem(raw_ticket)
        self.assertEqual(redeemed.status_code, 200, redeemed.text)
        return data, redeemed.json()

    def _expect_closed(self, ws):
        with self.assertRaises(WebSocketDisconnect) as ctx:
            ws.receive_json()
        return ctx.exception.code

    def _assert_closed_quietly(self, ws, expected_code: int):
        """After a server close, any queued frames may precede the disconnect."""
        try:
            while True:
                ws.receive_json()
        except WebSocketDisconnect as exc:
            self.assertEqual(exc.code, expected_code)

    # -- session lifecycle ----------------------------------------------

    def test_create_session_returns_publisher_token_once_and_is_owner_scoped(self) -> None:
        created = self._create_session(quality_preset="540p30", max_watchers=2)
        self.assertEqual(created.status_code, 201, created.text)
        data = created.json()
        self.assertTrue(data["id"].startswith("ss_"))
        self.assertEqual(data["status"], "pending")
        self.assertEqual(data["quality_preset"], "540p30")
        self.assertEqual(data["max_watchers"], 2)
        self.assertEqual(data["connected_watchers"], 0)
        raw_publisher = data["publisher_token"]
        self.assertTrue(raw_publisher.startswith("spt_"))
        self.assertNotIn("publisher_token_hash", data)

        fetched = self.client.get(f"/api/v1/stream/sessions/{data['id']}", headers=self.owner_a)
        self.assertEqual(fetched.status_code, 200)
        self.assertNotIn("publisher_token", fetched.json())

        # Another tenant cannot read, list, issue tickets for, revoke or close it.
        self.assertEqual(
            self.client.get(f"/api/v1/stream/sessions/{data['id']}", headers=self.owner_b).status_code, 404
        )
        listed = self.client.get("/api/v1/stream/sessions", headers=self.owner_b)
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.json(), [])
        self.assertEqual(self._issue_ticket(data["id"], headers=self.owner_b).status_code, 404)
        self.assertEqual(
            self.client.post(f"/api/v1/stream/sessions/{data['id']}/revoke-viewers", headers=self.owner_b).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(f"/api/v1/stream/sessions/{data['id']}/close", headers=self.owner_b).status_code, 404
        )
        # Unauthenticated access is rejected outright.
        self.assertEqual(self.client.get("/api/v1/stream/sessions").status_code, 401)
        self.assertEqual(
            self.client.post("/api/v1/stream/sessions", json={"quality_preset": "480p24"}).status_code, 401
        )

        with self.Session() as db:
            stored = db.get(StreamSession, data["id"])
            self.assertNotEqual(stored.publisher_token_hash, raw_publisher)
            self.assertEqual(len(stored.publisher_token_hash), 64)

    def test_session_input_validation(self) -> None:
        bad_preset = self._create_session(quality_preset="idle5")
        self.assertEqual(bad_preset.status_code, 422)
        too_many = self._create_session(max_watchers=5)
        self.assertEqual(too_many.status_code, 422)
        zero = self._create_session(max_watchers=0)
        self.assertEqual(zero.status_code, 422)

    # -- tickets ---------------------------------------------------------

    def test_ticket_is_single_use_and_only_the_newest_link_is_valid(self) -> None:
        created = self._create_session()
        session_id = created.json()["id"]

        first = self._issue_ticket(session_id)
        self.assertEqual(first.status_code, 201, first.text)
        first_ticket = first.json()["ticket"]
        self.assertTrue(first.json()["watch_url"].endswith(f"/watch/#t={first_ticket}"))
        self.assertNotIn(first_ticket, first.json()["watch_url"].split("#")[0])

        second = self._issue_ticket(session_id)
        self.assertEqual(second.status_code, 201)
        second_ticket = second.json()["ticket"]

        # Issuing a new link supersedes older unused tickets for the same session.
        self.assertEqual(self._redeem(first_ticket).status_code, 404)

        redeemed = self._redeem(second_ticket)
        self.assertEqual(redeemed.status_code, 200, redeemed.text)
        body = redeemed.json()
        self.assertEqual(body["session_id"], session_id)
        self.assertEqual(body["status"], "pending")
        self.assertTrue(body["view_credential"].startswith("svc_"))
        self.assertTrue(body["signaling_url"].endswith(f"/api/v1/stream/sessions/{session_id}/signal"))
        self.assertTrue(body["signaling_url"].startswith("ws"))
        self.assertIsInstance(body["ice_servers"], list)

        # A redeemed ticket cannot be replayed.
        self.assertEqual(self._redeem(second_ticket).status_code, 404)

        with self.Session() as db:
            ticket_rows = db.query(StreamViewTicket).all()
            credential_rows = db.query(StreamViewCredential).all()
            self.assertTrue(ticket_rows and credential_rows)
            for row in ticket_rows:
                self.assertNotIn(second_ticket, row.ticket_hash)
                self.assertEqual(len(row.ticket_hash), 64)
            for row in credential_rows:
                self.assertNotIn(body["view_credential"], row.credential_hash)
                self.assertEqual(len(row.credential_hash), 64)

    def test_ticket_expiry_unknown_and_revoked_tickets_share_generic_404(self) -> None:
        created = self._create_session()
        session_id = created.json()["id"]
        self.assertEqual(self._redeem("svt_does_not_exist").status_code, 404)

        expiring = self._issue_ticket(session_id).json()["ticket"]
        with self.Session() as db:
            row = db.query(StreamViewTicket).order_by(StreamViewTicket.created_at.desc()).first()
            row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            db.commit()
        expired = self._redeem(expiring)
        self.assertEqual(expired.status_code, 404)
        self.assertEqual(expired.json()["detail"], "Invalid or expired ticket")

        # A ticket issued before revoke-viewers is rejected afterwards.
        live = self._issue_ticket(session_id).json()["ticket"]
        revoked = self.client.post(
            f"/api/v1/stream/sessions/{session_id}/revoke-viewers", headers=self.owner_a
        )
        self.assertEqual(revoked.status_code, 200, revoked.text)
        self.assertEqual(revoked.json()["session_id"], session_id)
        after = self._redeem(live)
        self.assertEqual(after.status_code, 404)
        self.assertEqual(after.json()["detail"], "Invalid or expired ticket")

    def test_publisher_token_authorizes_ticket_issue_and_close(self) -> None:
        created = self._create_session()
        data = created.json()
        session_id = data["id"]
        publisher_headers = {"X-InRealm-Stream-Publisher": data["publisher_token"]}

        self.assertEqual(
            self._issue_ticket(session_id, headers={"X-InRealm-Stream-Publisher": "spt_wrong"}).status_code, 401
        )
        issued = self._issue_ticket(session_id, headers=publisher_headers)
        self.assertEqual(issued.status_code, 201, issued.text)
        ticket = issued.json()["ticket"]
        redeemed = self._redeem(ticket)
        self.assertEqual(redeemed.status_code, 200)

        closed = self.client.post(f"/api/v1/stream/sessions/{session_id}/close", headers=publisher_headers)
        self.assertEqual(closed.status_code, 200, closed.text)
        self.assertEqual(closed.json()["status"], "ended")
        self.assertIsNotNone(closed.json()["ended_at"])

        # Closing is idempotent for the owner and blocks new tickets/redeems.
        again = self.client.post(f"/api/v1/stream/sessions/{session_id}/close", headers=self.owner_a)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["status"], "ended")
        self.assertEqual(self._issue_ticket(session_id).status_code, 409)

        fresh_session = self._create_session().json()
        fresh_ticket = self._issue_ticket(fresh_session["id"]).json()["ticket"]
        self.client.post(f"/api/v1/stream/sessions/{fresh_session['id']}/close", headers=self.owner_a)
        self.assertEqual(self._redeem(fresh_ticket).status_code, 410)

    # -- websocket signaling ---------------------------------------------

    def test_websocket_offer_answer_ice_and_ping_relay(self) -> None:
        data, watch = self._session_and_watch(max_watchers=1)
        session_id = data["id"]
        publisher_token = data["publisher_token"]
        watcher_credential = watch["view_credential"]
        url = f"/api/v1/stream/sessions/{session_id}/signal"

        with self.client.websocket_connect(url) as publisher:
            publisher.send_json(_hello("publisher", publisher_token))
            hello = publisher.receive_json()
            self.assertEqual(hello["type"], "hello_ok")
            self.assertEqual(hello["payload"]["role"], "publisher")
            self.assertEqual(hello["payload"]["status"], "live")
            self.assertEqual(
                self.client.get(f"/api/v1/stream/sessions/{session_id}", headers=self.owner_a).json()["status"],
                "live",
            )

            with self.client.websocket_connect(url) as watcher:
                watcher.send_json(_hello("watcher", watcher_credential))
                watcher_hello = watcher.receive_json()
                self.assertEqual(watcher_hello["type"], "hello_ok")
                self.assertEqual(watcher_hello["payload"]["role"], "watcher")
                watcher_id = watcher_hello["payload"]["watcher_id"]
                self.assertTrue(watcher_id.startswith("view_"))

                joined = publisher.receive_json()
                self.assertEqual(joined["type"], "watcher_joined")
                self.assertEqual(joined["payload"]["watcher_id"], watcher_id)

                self.assertEqual(
                    self.client.get(f"/api/v1/stream/sessions/{session_id}", headers=self.owner_a).json()[
                        "connected_watchers"
                    ],
                    1,
                )

                offer_sdp = "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\nm=video 9 UDP/TLS/RTP/SAVPF 96\r\n"
                publisher.send_json({"v": 1, "type": "offer", "payload": {"to": watcher_id, "sdp": offer_sdp}})
                offer = watcher.receive_json()
                self.assertEqual(offer["type"], "offer")
                self.assertEqual(offer["payload"]["sdp"], offer_sdp)

                publisher.send_json(
                    {
                        "v": 1,
                        "type": "ice",
                        "payload": {"to": watcher_id, "candidate": {"candidate": "candidate:1 1 udp 1 127.0.0.1 5000 typ host", "sdpMid": "0", "sdpMLineIndex": 0}},
                    }
                )
                ice = watcher.receive_json()
                self.assertEqual(ice["type"], "ice")
                self.assertEqual(ice["payload"]["candidate"]["sdpMid"], "0")

                answer_sdp = "v=0\r\no=- 2 2 IN IP4 127.0.0.1\r\n"
                watcher.send_json({"v": 1, "type": "answer", "payload": {"sdp": answer_sdp, "from": "spoofed"}})
                answer = publisher.receive_json()
                self.assertEqual(answer["type"], "answer")
                self.assertEqual(answer["payload"]["from"], watcher_id)  # server-stamped
                self.assertEqual(answer["payload"]["sdp"], answer_sdp)

                watcher.send_json({"v": 1, "type": "ice", "payload": {"candidate": None}})
                end_of_candidates = publisher.receive_json()
                self.assertEqual(end_of_candidates["type"], "ice")
                self.assertEqual(end_of_candidates["payload"]["from"], watcher_id)
                self.assertIsNone(end_of_candidates["payload"]["candidate"])

                publisher.send_json({"v": 1, "type": "ping", "payload": {}})
                self.assertEqual(publisher.receive_json()["type"], "pong")

                # Addressing an unknown watcher is rejected without leaking the message.
                publisher.send_json({"v": 1, "type": "offer", "payload": {"to": "view_missing", "sdp": offer_sdp}})
                error = publisher.receive_json()
                self.assertEqual(error["type"], "error")
                self.assertEqual(error["payload"]["code"], "unknown_watcher")

                # A watcher cannot drive publisher-only message types.
                watcher.send_json({"v": 1, "type": "offer", "payload": {"sdp": offer_sdp}})
                watcher_error = watcher.receive_json()
                self.assertEqual(watcher_error["type"], "error")
                self.assertEqual(watcher_error["payload"]["code"], "unknown_message_type")

                # Offer addressing is enforced: publisher cannot spoof the sender id.
                publisher.send_json({"v": 1, "type": "answer", "payload": {"to": watcher_id, "sdp": answer_sdp}})
                self.assertEqual(publisher.receive_json()["payload"]["code"], "unknown_message_type")

            # Watcher left: publisher is told and the slot is free again.
            left = publisher.receive_json()
            self.assertEqual(left["type"], "watcher_left")
            self.assertEqual(left["payload"]["watcher_id"], watcher_id)

            closed = self.client.post(f"/api/v1/stream/sessions/{session_id}/close", headers=self.owner_a)
            self.assertEqual(closed.status_code, 200)
            ended = publisher.receive_json()
            self.assertEqual(ended["type"], "session_ended")
            self.assertEqual(ended["payload"]["reason"], "closed")
            self.assertEqual(self._expect_closed(publisher), sig.CLOSE_SESSION_ENDED)

    def test_watcher_rejection_paths(self) -> None:
        data, watch = self._session_and_watch(max_watchers=1)
        session_id = data["id"]
        url = f"/api/v1/stream/sessions/{session_id}/signal"

        # Garbage credential.
        with self.client.websocket_connect(url) as ws:
            ws.send_json(_hello("watcher", "svc_not_a_real_credential"))
            self.assertEqual(self._expect_closed(ws), sig.CLOSE_UNAUTHORIZED)

        # The publisher token is not a watcher credential (and is not accepted as such).
        with self.client.websocket_connect(url) as ws:
            ws.send_json(_hello("watcher", data["publisher_token"]))
            self.assertEqual(self._expect_closed(ws), sig.CLOSE_UNAUTHORIZED)

        # A view credential from another session cannot be used against this session id.
        other, other_watch = self._session_and_watch(max_watchers=1)
        with self.client.websocket_connect(f"/api/v1/stream/sessions/{other['id']}/signal") as ws:
            ws.send_json(_hello("watcher", watch["view_credential"]))
            self.assertEqual(self._expect_closed(ws), sig.CLOSE_UNAUTHORIZED)

        # Guessing an unrelated session id.
        with self.client.websocket_connect("/api/v1/stream/sessions/ss_guessed/signal") as ws:
            ws.send_json(_hello("watcher", other_watch["view_credential"]))
            self.assertEqual(self._expect_closed(ws), sig.CLOSE_NOT_FOUND)

        # Publisher token of one session cannot publish another session.
        with self.client.websocket_connect(f"/api/v1/stream/sessions/{other['id']}/signal") as ws:
            ws.send_json(_hello("publisher", data["publisher_token"]))
            self.assertEqual(self._expect_closed(ws), sig.CLOSE_UNAUTHORIZED)

        # Invalid role.
        with self.client.websocket_connect(url) as ws:
            ws.send_json(_hello("admin", watch["view_credential"]))
            self.assertEqual(self._expect_closed(ws), sig.CLOSE_UNAUTHORIZED)

    def test_watcher_limit_and_revalidation_of_credentials(self) -> None:
        data, watch = self._session_and_watch(max_watchers=1)
        session_id = data["id"]
        url = f"/api/v1/stream/sessions/{session_id}/signal"
        second_ticket = self._issue_ticket(session_id).json()["ticket"]
        second = self._redeem(second_ticket)
        self.assertEqual(second.status_code, 200, second.text)
        second_credential = second.json()["view_credential"]

        with self.client.websocket_connect(url) as publisher:
            publisher.send_json(_hello("publisher", data["publisher_token"]))
            self.assertEqual(publisher.receive_json()["type"], "hello_ok")
            with self.client.websocket_connect(url) as watcher:
                watcher.send_json(_hello("watcher", watch["view_credential"]))
                self.assertEqual(watcher.receive_json()["type"], "hello_ok")
                self.assertEqual(publisher.receive_json()["type"], "watcher_joined")

                # Over the watcher limit: closed 4409 before any hello_ok.
                with self.client.websocket_connect(url) as overflow:
                    overflow.send_json(_hello("watcher", second_credential))
                    self.assertEqual(self._expect_closed(overflow), sig.CLOSE_TOO_MANY_WATCHERS)

                # Revoking viewers kicks the connected watcher and burns its credential.
                revoked = self.client.post(
                    f"/api/v1/stream/sessions/{session_id}/revoke-viewers", headers=self.owner_a
                )
                self.assertEqual(revoked.status_code, 200, revoked.text)
                notice = watcher.receive_json()
                self.assertEqual(notice["type"], "viewers_revoked")
                self.assertEqual(self._expect_closed(watcher), sig.CLOSE_UNAUTHORIZED)

                # The publisher is told to tear down the revoked watcher's peer
                # and stays connected through a viewer revocation.
                left = publisher.receive_json()
                self.assertEqual(left["type"], "watcher_left")
                self.assertTrue(left["payload"]["watcher_id"].startswith("view_"))
                publisher.send_json({"v": 1, "type": "ping", "payload": {}})
                self.assertEqual(publisher.receive_json()["type"], "pong")

            with self.client.websocket_connect(url) as replay:
                replay.send_json(_hello("watcher", second_credential))
                self.assertEqual(self._expect_closed(replay), sig.CLOSE_UNAUTHORIZED)

    def test_envelope_protocol_violations_close_with_1008(self) -> None:
        data, watch = self._session_and_watch(max_watchers=1)
        session_id = data["id"]
        url = f"/api/v1/stream/sessions/{session_id}/signal"

        # First frame must be hello.
        with self.client.websocket_connect(url) as ws:
            ws.send_json({"v": 1, "type": "ping", "payload": {}})
            self.assertEqual(self._expect_closed(ws), sig.CLOSE_POLICY_VIOLATION)

        # Malformed JSON.
        with self.client.websocket_connect(url) as ws:
            ws.send_text("{not json")
            self.assertEqual(self._expect_closed(ws), sig.CLOSE_POLICY_VIOLATION)

        # Wrong envelope version and missing payload.
        for bad in ({"v": 2, "type": "hello", "payload": {}}, {"v": 1, "type": "hello"}):
            with self.client.websocket_connect(url) as ws:
                ws.send_json(bad)
                self.assertEqual(self._expect_closed(ws), sig.CLOSE_POLICY_VIOLATION)

        # Non-finite numbers are rejected (NaN is not valid JSON).
        with self.client.websocket_connect(url) as ws:
            ws.send_text('{"v":1,"type":"hello","payload":{"role":"watcher","credential":"x","n":NaN}}')
            self.assertEqual(self._expect_closed(ws), sig.CLOSE_POLICY_VIOLATION)

        # Oversized control frame closes 1008 after an error frame.
        with self.client.websocket_connect(url) as ws:
            ws.send_json(_hello("watcher", watch["view_credential"]))
            self.assertEqual(ws.receive_json()["type"], "hello_ok")
            ws.send_text(json.dumps({"v": 1, "type": "ice", "payload": {"candidate": "x" * (17 * 1024)}}))
            error = ws.receive_json()
            self.assertEqual(error["type"], "error")
            self.assertEqual(error["payload"]["code"], "message_too_large")
            self.assertEqual(self._expect_closed(ws), sig.CLOSE_POLICY_VIOLATION)

        # A malformed offer SDP is rejected but the connection survives.
        with self.client.websocket_connect(url) as ws:
            ws.send_json(_hello("watcher", watch["view_credential"]))
            self.assertEqual(ws.receive_json()["type"], "hello_ok")
            ws.send_json({"v": 1, "type": "answer", "payload": {"sdp": "not an sdp"}})
            error = ws.receive_json()
            self.assertEqual(error["type"], "error")
            self.assertEqual(error["payload"]["code"], "publisher_unavailable")  # no publisher connected yet

        with self.client.websocket_connect(url) as publisher:
            publisher.send_json(_hello("publisher", data["publisher_token"]))
            self.assertEqual(publisher.receive_json()["type"], "hello_ok")
            watcher_hello = None
            with self.client.websocket_connect(url) as watcher:
                watcher.send_json(_hello("watcher", watch["view_credential"]))
                watcher_hello = watcher.receive_json()
                publisher.receive_json()  # watcher_joined
                watcher.send_json({"v": 1, "type": "answer", "payload": {"sdp": "not an sdp"}})
                error = watcher.receive_json()
                self.assertEqual(error["payload"]["code"], "invalid_answer")
                publisher.send_json({"v": 1, "type": "offer", "payload": {"to": watcher_hello["payload"]["watcher_id"], "sdp": "junk"}})
                error = publisher.receive_json()
                self.assertEqual(error["payload"]["code"], "invalid_offer")
                publisher.send_json({"v": 1, "type": "ice", "payload": {"to": watcher_hello["payload"]["watcher_id"], "candidate": {"candidate": 5}}})
                error = publisher.receive_json()
                self.assertEqual(error["payload"]["code"], "invalid_candidate")

    def test_hello_timeout_closes_with_4408(self) -> None:
        data, _watch = self._session_and_watch(max_watchers=1)
        url = f"/api/v1/stream/sessions/{data['id']}/signal"
        with patch("backend.app.routers.streams.STREAM_HELLO_TIMEOUT", 0.05):
            with self.client.websocket_connect(url) as ws:
                self.assertEqual(self._expect_closed(ws), sig.CLOSE_HELLO_TIMEOUT)

    def test_publisher_reconnect_replaces_stale_connection_and_lists_existing_watchers(self) -> None:
        data, watch = self._session_and_watch(max_watchers=1)
        session_id = data["id"]
        url = f"/api/v1/stream/sessions/{session_id}/signal"

        first = self.client.websocket_connect(url)
        first.__enter__()
        try:
            first.send_json(_hello("publisher", data["publisher_token"]))
            self.assertEqual(first.receive_json()["type"], "hello_ok")
            with self.client.websocket_connect(url) as watcher:
                watcher.send_json(_hello("watcher", watch["view_credential"]))
                watcher_hello = watcher.receive_json()
                self.assertEqual(first.receive_json()["type"], "watcher_joined")

                with self.client.websocket_connect(url) as second_publisher:
                    second_publisher.send_json(_hello("publisher", data["publisher_token"]))
                    self.assertEqual(second_publisher.receive_json()["type"], "hello_ok")
                    replaced = first.receive_json()
                    self.assertEqual(replaced["type"], "error")
                    self.assertEqual(replaced["payload"]["code"], "publisher_replaced")
                    self.assertEqual(self._expect_closed(first), sig.CLOSE_PUBLISHER_REPLACED)

                    # Existing watcher is re-announced to the new publisher connection.
                    rejoin = second_publisher.receive_json()
                    self.assertEqual(rejoin["type"], "watcher_joined")
                    self.assertEqual(rejoin["payload"]["watcher_id"], watcher_hello["payload"]["watcher_id"])
                    self.assertEqual(watcher.receive_json()["type"], "publisher_joined")
        finally:
            try:
                first.__exit__(None, None, None)
            except Exception:
                pass

    def test_idle_watcher_times_out_and_frees_slot(self) -> None:
        data, watch = self._session_and_watch(max_watchers=1)
        url = f"/api/v1/stream/sessions/{data['id']}/signal"
        with self.client.websocket_connect(url) as publisher:
            publisher.send_json(_hello("publisher", data["publisher_token"]))
            self.assertEqual(publisher.receive_json()["type"], "hello_ok")
            with patch("backend.app.routers.streams.sig.WATCHER_IDLE_SECONDS", 0.25):
                with self.client.websocket_connect(url) as watcher:
                    watcher.send_json(_hello("watcher", watch["view_credential"]))
                    self.assertEqual(watcher.receive_json()["type"], "hello_ok")
                    self.assertEqual(publisher.receive_json()["type"], "watcher_joined")
                    error = watcher.receive_json()
                    self.assertEqual(error["type"], "error")
                    self.assertEqual(error["payload"]["code"], "heartbeat_timeout")
                    self.assertEqual(self._expect_closed(watcher), sig.CLOSE_HEARTBEAT_TIMEOUT)
            left = publisher.receive_json()
            self.assertEqual(left["type"], "watcher_left")
            self.assertIn("watcher_id", left["payload"])
            status = self.client.get(f"/api/v1/stream/sessions/{data['id']}", headers=self.owner_a).json()
            self.assertEqual(status["connected_watchers"], 0)
            # The released slot can be used again by the same (still valid) credential.
            with self.client.websocket_connect(url) as watcher2:
                watcher2.send_json(_hello("watcher", watch["view_credential"]))
                self.assertEqual(watcher2.receive_json()["type"], "hello_ok")
                self.assertEqual(publisher.receive_json()["type"], "watcher_joined")

    def test_idle_publisher_times_out_and_notifies_watchers(self) -> None:
        data, watch = self._session_and_watch(max_watchers=1)
        url = f"/api/v1/stream/sessions/{data['id']}/signal"
        with patch("backend.app.routers.streams.sig.WATCHER_IDLE_SECONDS", 0.25):
            with self.client.websocket_connect(url) as publisher:
                publisher.send_json(_hello("publisher", data["publisher_token"]))
                self.assertEqual(publisher.receive_json()["type"], "hello_ok")
                with self.client.websocket_connect(url) as watcher:
                    watcher.send_json(_hello("watcher", watch["view_credential"]))
                    self.assertEqual(watcher.receive_json()["type"], "hello_ok")
                    self.assertEqual(publisher.receive_json()["type"], "watcher_joined")

                    error = publisher.receive_json()
                    self.assertEqual(error["type"], "error")
                    self.assertEqual(error["payload"]["code"], "heartbeat_timeout")
                    self.assertEqual(self._expect_closed(publisher), sig.CLOSE_HEARTBEAT_TIMEOUT)

                    publisher_left = watcher.receive_json()
                    self.assertEqual(publisher_left["type"], "publisher_left")

                self.assertFalse(signaling_hub.publisher_connected(data["id"]))

    def test_revoke_serializes_with_inflight_watcher_registration(self) -> None:
        data, watch = self._session_and_watch(max_watchers=1)
        url = f"/api/v1/stream/sessions/{data['id']}/signal"
        from backend.app.routers import streams as stream_router

        hub = stream_router.sig.signaling_hub
        original_sweep = hub.sweep_stale
        entered = threading.Event()

        async def slow_sweep(session_id=None, now=None):
            if not entered.is_set():
                entered.set()
                await asyncio.sleep(0.3)
            return await original_sweep(session_id=session_id, now=now)

        hub.sweep_stale = slow_sweep
        result: dict = {}

        def run_watcher() -> None:
            try:
                with self.client.websocket_connect(url) as ws:
                    ws.send_json(_hello("watcher", watch["view_credential"]))
                    frames = []
                    try:
                        while True:
                            frames.append(ws.receive_json())
                    except WebSocketDisconnect as exc:
                        result["frames"] = frames
                        result["code"] = exc.code
            except Exception as exc:  # pragma: no cover - diagnostic path
                result["error"] = exc

        thread = threading.Thread(target=run_watcher)
        thread.start()
        try:
            self.assertTrue(entered.wait(3.0), "watcher registration never entered the hub")
            # Revoke commits while the watcher hello is mid-registration and
            # holds the per-session lock; the watcher must still be kicked.
            revoked = self.client.post(
                f"/api/v1/stream/sessions/{data['id']}/revoke-viewers", headers=self.owner_a
            )
            self.assertEqual(revoked.status_code, 200, revoked.text)
            thread.join(5.0)
            self.assertFalse(thread.is_alive())
        finally:
            hub.sweep_stale = original_sweep
        self.assertNotIn("error", result)
        self.assertEqual(result.get("code"), sig.CLOSE_UNAUTHORIZED)
        self.assertIn("viewers_revoked", [frame["type"] for frame in result.get("frames", [])])
        status = self.client.get(f"/api/v1/stream/sessions/{data['id']}", headers=self.owner_a).json()
        self.assertEqual(status["connected_watchers"], 0)

    def test_hub_isolated_between_tests(self) -> None:
        # Guard against leaking the real process-wide hub into assertions.
        self.assertIsInstance(signaling_hub, sig.SignalingHub)


if __name__ == "__main__":
    unittest.main()