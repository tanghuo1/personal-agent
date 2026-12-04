"""P0 daemon transport tests: subscribe/unsubscribe, /api/sessions, fan-out.

Offline only: temp dirs, no network, no Magpie. ``daemon.runtime.run_agent``
is patched with a fake that drives the real callback surface.
"""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from daemon import protocol
from daemon.server import create_app


class DaemonP0ServerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        self.app = create_app(
            {
                "data_dir": self.data_dir,
                "approval_timeout": 0.3,
                "web_dir": self.data_dir / "missing-web",
            }
        )
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.token = self.app.state.daemon.token
        # Safety net: no test may reach a real model gateway.
        patcher = mock.patch(
            "daemon.runtime.run_agent", side_effect=self._default_agent
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _default_agent(text, **kwargs):
        kwargs["callbacks"].fire_chunk(text)
        return text

    @contextmanager
    def open_socket(self, session_id: str = "s1", last_seq: int = 0):
        with self.client.websocket_connect("/ws") as socket:
            hello = protocol.hello(self.token)
            hello.update(sessionId=session_id, lastSeq=last_seq)
            socket.send_json(hello)
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_WELCOME)
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_SNAPSHOT)
            yield socket

    @staticmethod
    def until(socket, kind: str, name: str | None = None) -> dict:
        for _ in range(200):
            message = socket.receive_json()
            protocol.validate_server_message(message)
            if message["type"] == protocol.SERVER_ERROR:
                raise AssertionError(f"Daemon error: {message}")
            if message["type"] == kind and (name is None or message.get("name") == name):
                return message
        raise AssertionError(f"Did not receive {kind} {name}")

    def _seed_session(self, session_id: str, texts: tuple[str, ...]) -> int:
        """Write events into a session without a socket; returns the last seq."""
        store = self.app.state.store
        events = self.app.state.events
        store.upsert_session(session_id, model="m1", permission_mode="ask")
        for index, text in enumerate(texts, start=1):
            events.publish(
                session_id,
                f"t{index}",
                protocol.EVENT_ASSISTANT_DELTA,
                {"text": text},
            )
        return events.last_seq(session_id)

    # -- subscribe / unsubscribe ------------------------------------------

    def test_subscribe_sends_snapshot_then_replay(self) -> None:
        last_seq = self._seed_session("s1", ("a", "b", "c"))
        with self.open_socket("other") as socket:
            socket.send_json(protocol.subscribe("s1", 0))
            snapshot = socket.receive_json()
            self.assertEqual(snapshot["type"], protocol.SERVER_SNAPSHOT)
            self.assertEqual(snapshot["sessionId"], "s1")
            self.assertEqual(snapshot["lastSeq"], last_seq)
            self.assertFalse(snapshot["isStreaming"])
            self.assertEqual(snapshot["pendingApprovals"], [])

            replayed = []
            for _ in range(3):
                message = socket.receive_json()
                self.assertEqual(message["type"], protocol.SERVER_EVENT)
                self.assertEqual(message["sessionId"], "s1")
                replayed.append(message)
            self.assertEqual([event["seq"] for event in replayed], [1, 2, 3])

    def test_subscribe_replays_only_events_after_cursor(self) -> None:
        last_seq = self._seed_session("s1", ("a", "b", "c"))
        with self.open_socket("other") as socket:
            socket.send_json(protocol.subscribe("s1", last_seq - 1))
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_SNAPSHOT)
            event = socket.receive_json()
            self.assertEqual(event["type"], protocol.SERVER_EVENT)
            self.assertEqual(event["seq"], last_seq)

    def test_subscribe_is_idempotent_and_still_replays(self) -> None:
        self._seed_session("s1", ("a", "b"))
        with self.open_socket("other") as socket:
            socket.send_json(protocol.subscribe("s1", 0))
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_SNAPSHOT)
            for _ in range(2):
                self.assertEqual(socket.receive_json()["type"], protocol.SERVER_EVENT)

            # Second subscribe on the same connection: snapshot + replay again.
            socket.send_json(protocol.subscribe("s1", 0))
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_SNAPSHOT)
            for _ in range(2):
                message = socket.receive_json()
                self.assertEqual(message["type"], protocol.SERVER_EVENT)
                self.assertIn(message["seq"], (1, 2))

    def test_subscribe_to_unknown_session_returns_empty_snapshot(self) -> None:
        with self.open_socket("other") as socket:
            socket.send_json(protocol.subscribe("never-seen", 0))
            snapshot = socket.receive_json()
            self.assertEqual(snapshot["type"], protocol.SERVER_SNAPSHOT)
            self.assertEqual(snapshot["sessionId"], "never-seen")
            self.assertEqual(snapshot["lastSeq"], 0)
            self.assertEqual(snapshot["pendingApprovals"], [])

    def test_replayed_backlog_precedes_live_events(self) -> None:
        """A live event must not overtake the backlog it follows.

        A client that dedups by ``(sessionId, seq)`` would drop the backlog
        entries it never saw if a live event arrived first.
        """
        last_seq = self._seed_session("s1", ("a", "b"))
        with self.open_socket("other") as socket:
            socket.send_json(protocol.subscribe("s1", 0))
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_SNAPSHOT)
            first = socket.receive_json()
            self.assertEqual(first["seq"], 1)

            # Publish a live event while the backlog is still being drained.
            self.app.state.events.publish(
                "s1", "live", protocol.EVENT_ASSISTANT_DELTA, {"text": "live"}
            )
            seqs = [first["seq"]]
            for _ in range(2):
                message = socket.receive_json()
                self.assertEqual(message["type"], protocol.SERVER_EVENT)
                seqs.append(message["seq"])
            self.assertEqual(seqs, sorted(seqs))
            self.assertEqual(seqs, [1, 2, last_seq + 1])

    def test_multiple_sessions_per_connection(self) -> None:
        self._seed_session("alpha", ("x",))
        self._seed_session("beta", ("y",))
        with self.open_socket("other") as socket:
            socket.send_json(protocol.subscribe("alpha", 0))
            self.assertEqual(socket.receive_json()["sessionId"], "alpha")
            event = socket.receive_json()
            self.assertEqual(event["sessionId"], "alpha")

            socket.send_json(protocol.subscribe("beta", 0))
            self.assertEqual(socket.receive_json()["sessionId"], "beta")
            event = socket.receive_json()
            self.assertEqual(event["sessionId"], "beta")

    def test_unsubscribe_stops_events_and_receipts(self) -> None:
        self._seed_session("s1", ("a",))
        with self.open_socket("other") as socket:
            socket.send_json(protocol.subscribe("s1", 0))
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_SNAPSHOT)
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_EVENT)

            socket.send_json(protocol.unsubscribe("s1"))
            receipt = self.until(socket, protocol.SERVER_RECEIPT)
            self.assertEqual(receipt["status"], protocol.RECEIPT_ACCEPTED)

            # Events published after the unsubscribe must not reach the socket.
            self.app.state.events.publish(
                "s1", "t9", protocol.EVENT_ASSISTANT_DELTA, {"text": "late"}
            )

            # A prompt for another session proves the socket still works while
            # the unsubscribed session stays silent.
            def fake_agent(text, **kwargs):
                kwargs["callbacks"].fire_chunk("hello")
                return "hello"

            with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
                socket.send_json(protocol.prompt("r1", "other", "hi"))
                self.until(socket, protocol.SERVER_RECEIPT)
                seen = []
                for _ in range(4):
                    message = socket.receive_json()
                    if message["type"] == protocol.SERVER_EVENT:
                        seen.append(message)
                    if any(
                        event["name"] == protocol.EVENT_TURN_END for event in seen
                    ):
                        break
                self.assertTrue(seen)
                self.assertTrue(all(event["sessionId"] == "other" for event in seen))

    def test_unsubscribe_unknown_session_is_a_no_op_receipt(self) -> None:
        with self.open_socket("s1") as socket:
            socket.send_json(protocol.unsubscribe("never-subscribed"))
            receipt = self.until(socket, protocol.SERVER_RECEIPT)
            self.assertEqual(receipt["status"], protocol.RECEIPT_ACCEPTED)

    def test_hello_auto_subscribes_and_replays(self) -> None:
        self._seed_session("s1", ("a", "b"))
        with self.client.websocket_connect("/ws") as socket:
            hello = protocol.hello(self.token)
            hello.update(sessionId="s1", lastSeq=0)
            socket.send_json(hello)
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_WELCOME)
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_SNAPSHOT)
            for _ in range(2):
                event = socket.receive_json()
                self.assertEqual(event["type"], protocol.SERVER_EVENT)
                self.assertEqual(event["sessionId"], "s1")

    # -- /api/sessions -----------------------------------------------------

    def test_api_sessions_requires_token(self) -> None:
        response = self.client.get("/api/sessions")
        self.assertEqual(response.status_code, 401)
        self.assertIn("error", response.json())

        response = self.client.get("/api/sessions", headers={"X-PA-Token": "wrong"})
        self.assertEqual(response.status_code, 401)

    def test_api_sessions_lists_sessions_newest_first(self) -> None:
        store = self.app.state.store
        store.upsert_session("old", model="m1", permission_mode="ask")
        store.upsert_session("new", model="m2", permission_mode="readonly", mode="plan")
        store.upsert_session("old", model="m1", permission_mode="ask")

        response = self.client.get("/api/sessions", headers={"X-PA-Token": self.token})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual([item["id"] for item in payload["sessions"]], ["old", "new"])
        first = payload["sessions"][0]
        self.assertEqual(first["model"], "m1")
        self.assertEqual(first["permissionMode"], "ask")
        self.assertEqual(first["mode"], "normal")
        self.assertIsInstance(first["stateVersion"], int)
        self.assertIsInstance(first["createdAt"], float)
        self.assertIsInstance(first["updatedAt"], float)

    def test_api_sessions_is_empty_without_sessions(self) -> None:
        response = self.client.get("/api/sessions", headers={"X-PA-Token": self.token})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"sessions": []})

    # -- concurrency over the wire ----------------------------------------

    def test_two_sessions_stream_concurrently(self) -> None:
        barrier = threading.Barrier(2, timeout=2.0)

        def fake_agent(text, **kwargs):
            barrier.wait()
            kwargs["callbacks"].fire_chunk(f"chunk:{text}")
            return f"reply:{text}"

        with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
            with self.open_socket("alpha") as first, self.open_socket("beta") as second:
                first.send_json(protocol.prompt("r1", "alpha", "one"))
                second.send_json(protocol.prompt("r2", "beta", "two"))
                self.until(first, protocol.SERVER_RECEIPT)
                self.until(second, protocol.SERVER_RECEIPT)

                alpha_events: list[dict] = []
                beta_events: list[dict] = []
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and (
                    len(alpha_events) < 4 or len(beta_events) < 4
                ):
                    for socket, bucket in ((first, alpha_events), (second, beta_events)):
                        if len(bucket) >= 4:
                            continue
                        try:
                            message = socket.receive_json()
                        except Exception:
                            continue
                        if message["type"] == protocol.SERVER_EVENT:
                            bucket.append(message)
                self.assertTrue(alpha_events)
                self.assertTrue(beta_events)
                self.assertTrue(all(event["sessionId"] == "alpha" for event in alpha_events))
                self.assertTrue(all(event["sessionId"] == "beta" for event in beta_events))
                self.assertEqual(
                    [
                        event["data"]["text"]
                        for event in alpha_events
                        if event["name"] == protocol.EVENT_ASSISTANT_DONE
                    ],
                    ["reply:one"],
                )
                self.assertEqual(
                    [
                        event["data"]["text"]
                        for event in beta_events
                        if event["name"] == protocol.EVENT_ASSISTANT_DONE
                    ],
                    ["reply:two"],
                )

        # Per-session replay stays separate.
        alpha = self.app.state.events.replay("alpha", 0)
        beta = self.app.state.events.replay("beta", 0)
        self.assertTrue(all(event["sessionId"] == "alpha" for event in alpha))
        self.assertTrue(all(event["sessionId"] == "beta" for event in beta))
        self.assertEqual([event["seq"] for event in alpha], list(range(1, len(alpha) + 1)))
        self.assertEqual([event["seq"] for event in beta], list(range(1, len(beta) + 1)))


if __name__ == "__main__":
    unittest.main()
