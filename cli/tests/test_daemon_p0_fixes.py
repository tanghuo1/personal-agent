"""P0 review fixes: session freshness, hello semantics, stream close, grants.

Offline only: temp dirs, no network, no Magpie. ``daemon.runtime.run_agent``
is patched with a fake that drives the real callback surface.
"""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from daemon import protocol
from daemon.approvals import ApprovalRegistry
from daemon.events import EventHub
from daemon.runtime import Runtime
from daemon.server import (
    MAX_SUBSCRIPTIONS_PER_CONNECTION,
    Connection,
    _SessionStream,
    create_app,
)
from daemon.store import Store


class SessionStreamTest(unittest.TestCase):
    """Direct tests of the per-session delivery barrier."""

    def test_hold_buffers_and_release_drains_in_order(self) -> None:
        delivered: list[dict] = []
        stream = _SessionStream(delivered.append)
        stream.hold()
        stream.offer({"seq": 1, "name": "a"})
        stream.offer({"seq": 2, "name": "b"})
        self.assertEqual(delivered, [])

        stream.release(0)
        self.assertEqual([event["seq"] for event in delivered], [1, 2])

    def test_release_drops_events_covered_by_the_replay(self) -> None:
        delivered: list[dict] = []
        stream = _SessionStream(delivered.append)
        stream.offer({"seq": 1})
        stream.offer({"seq": 2})
        stream.offer({"seq": 3})
        stream.release(2)
        self.assertEqual([event["seq"] for event in delivered], [3])

    def test_live_delivery_after_release_is_immediate(self) -> None:
        delivered: list[dict] = []
        stream = _SessionStream(delivered.append)
        stream.release(0)
        stream.offer({"seq": 9})
        self.assertEqual([event["seq"] for event in delivered], [9])

    def test_close_drops_pending_and_blocks_later_events(self) -> None:
        delivered: list[dict] = []
        stream = _SessionStream(delivered.append)
        stream.offer({"seq": 1})
        stream.close()
        # Nothing that was buffered before the close may be delivered.
        self.assertEqual(delivered, [])
        stream.release(0)
        stream.offer({"seq": 2})
        self.assertEqual(delivered, [])

    def test_dead_sink_does_not_break_delivery(self) -> None:
        def sink(event: dict) -> None:
            raise RuntimeError("client gone")

        stream = _SessionStream(sink)
        stream.release(0)
        stream.offer({"seq": 1})  # must not raise

    def test_close_racing_with_offer_never_delivers_after_close(self) -> None:
        """A concurrent close must not let an event slip through."""
        for _ in range(50):
            delivered: list[dict] = []
            stream = _SessionStream(delivered.append)
            stream.release(0)
            start = threading.Event()
            offered = threading.Event()

            def offer() -> None:
                start.set()
                stream.offer({"seq": 1})
                offered.set()

            worker = threading.Thread(target=offer)
            worker.start()
            start.wait(1)
            stream.close()
            worker.join(1)
            self.assertTrue(offered.is_set())
            # Once close() returned, no further delivery may happen.
            delivered_before = len(delivered)
            stream.offer({"seq": 2})
            self.assertEqual(len(delivered), delivered_before)
            if delivered:
                self.assertEqual([event["seq"] for event in delivered], [1])


class StoreSessionFreshnessTest(unittest.TestCase):
    """``append_event`` must keep the session row in sync with the stream."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name)

    def test_append_event_bumps_updated_at_and_state_version(self) -> None:
        self.store.upsert_session("s1", model="m1")
        before = self.store.get_session("s1")

        self.store.append_event(
            "s1", protocol.event(1, "t1", protocol.EVENT_ASSISTANT_DELTA, {"text": "x"})
        )
        after = self.store.get_session("s1")
        self.assertEqual(after["state_version"], before["state_version"] + 1)
        self.assertGreater(after["updated_at"], before["updated_at"])

    def test_event_stream_reorders_the_session_list(self) -> None:
        self.store.upsert_session("first")
        self.store.upsert_session("second")
        self.assertEqual(
            [session["id"] for session in self.store.list_sessions()], ["second", "first"]
        )
        # Touching "first" with an event must move it to the top.
        self.store.append_event(
            "first", protocol.event(1, "t1", protocol.EVENT_ASSISTANT_DELTA, {"text": "x"})
        )
        self.assertEqual(
            [session["id"] for session in self.store.list_sessions()], ["first", "second"]
        )

    def test_session_updated_event_carries_the_summary(self) -> None:
        self.store.upsert_session("s1", model="m1", permission_mode="ask")
        summary = self.store.append_event(
            "s1",
            protocol.event(
                1, "t1", protocol.EVENT_SESSION_UPDATED, {"id": "s1", "model": "m1"}
            ),
        )
        self.assertEqual(summary["id"], "s1")
        self.assertEqual(summary["model"], "m1")
        self.assertEqual(summary["permissionMode"], "ask")
        self.assertEqual(summary["mode"], "normal")
        self.assertIsInstance(summary["stateVersion"], int)
        self.assertIsInstance(summary["updatedAt"], float)

        stored = self.store.list_events("s1", 0)[0]
        self.assertEqual(stored["data"]["id"], "s1")
        self.assertEqual(stored["data"]["permissionMode"], "ask")
        self.assertEqual(stored["data"]["stateVersion"], summary["stateVersion"])

    def test_clear_session_always_allowed_only_touches_that_session(self) -> None:
        self.store.upsert_session("s1")
        self.store.upsert_session("s2")
        first = self.store.create_approval("s1", "write_file", {"path": "a"})
        self.store.resolve_approval(first["id"], protocol.APPROVAL_ALLOW_ALWAYS)
        other = self.store.create_approval("s2", "write_file", {"path": "b"})
        self.store.resolve_approval(other["id"], protocol.APPROVAL_ALLOW_ALWAYS)

        self.assertEqual(self.store.clear_session_always_allowed("s1"), 1)
        self.assertFalse(self.store.is_tool_always_allowed("s1", "write_file"))
        self.assertTrue(self.store.is_tool_always_allowed("s2", "write_file"))


class AlwaysAllowedPolicyTest(unittest.TestCase):
    """``allow_always`` is downgraded for every tool; nothing is remembered."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        self.store = Store(self.data_dir)
        self.events = EventHub(self.store)
        self.runtime = Runtime(
            self.store,
            self.events,
            ApprovalRegistry(),
            data_dir=self.data_dir,
            approval_timeout=5.0,
        )
        self.addCleanup(self.runtime.close)

    @staticmethod
    def _wait_for_approval(runtime: Runtime) -> dict:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            pending = runtime.approvals.pending()
            if pending:
                return pending[0]
            time.sleep(0.005)
        raise AssertionError("no approval was requested")

    @staticmethod
    def _wait_for_idle(runtime: Runtime, session_id: str) -> None:
        """Wait until the session has no active turn and its lock is free."""
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if not runtime.is_streaming(session_id):
                lock = runtime._session_lock(session_id)
                if lock.acquire(blocking=False):
                    lock.release()
                    return
            time.sleep(0.005)
        raise AssertionError(f"session {session_id} did not become idle")

    def _ask(self, tool: str, text: str) -> dict:
        def fake_agent(text, **kwargs):
            return kwargs["approval_handler"](tool, {"command": text}, {"message": "confirm"})

        with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
            turn = self.runtime.start_turn("s1", f"r-{text}", text)
            approval = self._wait_for_approval(self.runtime)
            self.runtime.approvals.resolve(
                approval["id"], protocol.APPROVAL_ALLOW_ALWAYS
            )
            self._wait_for_idle(self.runtime, "s1")
        return approval

    def test_run_shell_allow_always_is_not_persisted(self) -> None:
        self._ask("run_shell", "echo one")
        self.assertFalse(self.store.is_tool_always_allowed("s1", "run_shell"))
        with self.store._connection() as connection:
            rows = connection.execute(
                "SELECT decision FROM approvals WHERE session_id = 's1'"
            ).fetchall()
        self.assertEqual([row["decision"] for row in rows], [protocol.APPROVAL_ALLOW_ONCE])

    def test_run_shell_asks_again_on_the_next_turn(self) -> None:
        self._ask("run_shell", "echo one")
        prompts: list[str] = []

        def fake_agent(text, **kwargs):
            prompts.append(text)
            return kwargs["approval_handler"](
                "run_shell", {"command": text}, {"message": "confirm"}
            )

        with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
            turn = self.runtime.start_turn("s1", "r2", "echo two")
            # The second call must ask again instead of reusing the grant.
            approval = self._wait_for_approval(self.runtime)
            self.runtime.approvals.resolve(approval["id"], protocol.APPROVAL_ALLOW_ONCE)
            self._wait_for_idle(self.runtime, "s1")
        self.assertEqual(prompts, ["echo two"])

    def test_write_file_allow_always_is_downgraded(self) -> None:
        self._ask("write_file", "notes.txt")
        self.assertFalse(self.store.is_tool_always_allowed("s1", "write_file"))
        with self.store._connection() as connection:
            rows = connection.execute(
                "SELECT decision FROM approvals WHERE session_id = 's1'"
            ).fetchall()
        self.assertEqual([row["decision"] for row in rows], [protocol.APPROVAL_ALLOW_ONCE])

    def test_approval_resolved_reports_an_effective_single_call(self) -> None:
        self._ask("run_shell", "echo one")
        events = self.events.replay("s1", 0)
        resolved = [
            event for event in events
            if event["name"] == protocol.EVENT_APPROVAL_RESOLVED
        ]
        self.assertEqual(len(resolved), 1)
        # The client asked for "always"; the daemon reports what it granted.
        self.assertEqual(resolved[0]["data"]["decision"], protocol.APPROVAL_ALLOW_ONCE)
        self.assertFalse(resolved[0]["data"]["remembered"])

    def test_approval_request_carries_a_risk_level(self) -> None:
        self._ask("run_shell", "echo one")
        events = self.events.replay("s1", 0)
        requests = [
            event for event in events
            if event["name"] == protocol.EVENT_APPROVAL_REQUEST
        ]
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["data"]["risk"], "high")
        self.assertEqual(requests[0]["data"]["tool"], "run_shell")

    def test_permission_mode_change_clears_legacy_grants(self) -> None:
        self._ask("write_file", "notes.txt")
        legacy = self.store.create_approval("s1", "write_file", {"path": "old.txt"})
        self.store.resolve_approval(legacy["id"], protocol.APPROVAL_ALLOW_ALWAYS)
        self.assertTrue(self.store.is_tool_always_allowed("s1", "write_file"))

        def fake_agent(text, **kwargs):
            return kwargs["approval_handler"](
                "write_file", {"path": text}, {"message": "confirm"}
            )

        with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
            turn = self.runtime.start_turn("s1", "r2", "again", permission_mode="readonly")
            # The stored grant is gone: the tool asks again.
            approval = self._wait_for_approval(self.runtime)
            self.runtime.approvals.resolve(approval["id"], protocol.APPROVAL_ALLOW_ONCE)
            self._wait_for_idle(self.runtime, "s1")
        self.assertFalse(self.store.is_tool_always_allowed("s1", "write_file"))


class SessionUpdatedEventTest(unittest.TestCase):
    """The runtime announces the session summary when a turn ends."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        self.store = Store(self.data_dir)
        self.events = EventHub(self.store)
        self.runtime = Runtime(
            self.store,
            self.events,
            ApprovalRegistry(),
            data_dir=self.data_dir,
            approval_timeout=5.0,
        )
        self.addCleanup(self.runtime.close)

    def test_turn_end_is_followed_by_session_updated(self) -> None:
        def fake_agent(text, **kwargs):
            kwargs["callbacks"].fire_chunk("hello")
            return "hello"

        with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
            self.runtime.start_turn("s1", "r1", "hi", permission_mode="ask")
            deadline = time.monotonic() + 2.0
            names: list[str] = []
            while time.monotonic() < deadline:
                names = [
                    event["name"] for event in self.events.replay("s1", 0)
                ]
                if protocol.EVENT_SESSION_UPDATED in names:
                    break
                time.sleep(0.005)

        self.assertIn(protocol.EVENT_TURN_END, names)
        self.assertIn(protocol.EVENT_SESSION_UPDATED, names)
        self.assertLess(
            names.index(protocol.EVENT_TURN_END),
            names.index(protocol.EVENT_SESSION_UPDATED),
        )

        events = self.events.replay("s1", 0)
        updated = events[names.index(protocol.EVENT_SESSION_UPDATED)]["data"]
        self.assertEqual(updated["id"], "s1")
        self.assertIn("model", updated)
        self.assertEqual(updated["permissionMode"], "ask")
        self.assertEqual(updated["mode"], "normal")
        self.assertIsInstance(updated["stateVersion"], int)
        self.assertIsInstance(updated["updatedAt"], float)


class DaemonTransportTest(unittest.TestCase):
    """Transport level checks for the P0 review fixes."""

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
        patcher = mock.patch(
            "daemon.runtime.run_agent", side_effect=self._default_agent
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _default_agent(text, **kwargs):
        kwargs["callbacks"].fire_chunk(text)
        return text

    def test_hello_without_session_id_creates_nothing(self) -> None:
        with self.client.websocket_connect("/ws") as socket:
            socket.send_json(protocol.hello(self.token))
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_WELCOME)
        self.assertEqual(self.app.state.store.list_sessions(), [])
        self.assertEqual(self.app.state.events.last_seq("default"), 0)

    def test_hello_resume_does_not_create_a_session(self) -> None:
        self.app.state.store.upsert_session("s1", model="m1", permission_mode="ask")
        self.app.state.events.publish(
            "s1", "t1", protocol.EVENT_ASSISTANT_DELTA, {"text": "a"}
        )
        self.app.state.events.publish(
            "s1", "t1", protocol.EVENT_ASSISTANT_DELTA, {"text": "b"}
        )
        with self.client.websocket_connect("/ws") as socket:
            hello = protocol.hello(self.token)
            hello.update(sessionId="s1", lastSeq=1)
            socket.send_json(hello)
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_WELCOME)
            snapshot = socket.receive_json()
            self.assertEqual(snapshot["type"], protocol.SERVER_SNAPSHOT)
            self.assertEqual(snapshot["sessionId"], "s1")
            event = socket.receive_json()
            self.assertEqual(event["type"], protocol.SERVER_EVENT)
            self.assertEqual(event["seq"], 2)

        # The session existed before; the handshake must not have added one.
        self.assertEqual(
            [session["id"] for session in self.app.state.store.list_sessions()], ["s1"]
        )

    def test_hello_rejects_an_invalid_session_id(self) -> None:
        with self.client.websocket_connect("/ws") as socket:
            hello = protocol.hello(self.token)
            hello.update(sessionId="../escape", lastSeq=0)
            socket.send_json(hello)
            response = socket.receive_json()
            self.assertEqual(response["code"], protocol.ERROR_BAD_MESSAGE)

    def test_subscribe_rejects_an_invalid_session_id(self) -> None:
        with self.client.websocket_connect("/ws") as socket:
            socket.send_json(protocol.hello(self.token))
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_WELCOME)
            socket.send_json(protocol.subscribe("../escape", 0))
            response = socket.receive_json()
            self.assertEqual(response["type"], protocol.SERVER_ERROR)
            self.assertEqual(response["code"], protocol.ERROR_BAD_MESSAGE)

    def test_unsubscribe_rejects_an_invalid_session_id(self) -> None:
        with self.client.websocket_connect("/ws") as socket:
            socket.send_json(protocol.hello(self.token))
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_WELCOME)
            socket.send_json(protocol.unsubscribe("../escape"))
            response = socket.receive_json()
            self.assertEqual(response["type"], protocol.SERVER_ERROR)
            self.assertEqual(response["code"], protocol.ERROR_BAD_MESSAGE)

    def test_subscription_cap_is_enforced(self) -> None:
        with self.client.websocket_connect("/ws") as socket:
            socket.send_json(protocol.hello(self.token))
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_WELCOME)
            for index in range(MAX_SUBSCRIPTIONS_PER_CONNECTION):
                socket.send_json(protocol.subscribe(f"s{index}", 0))
            # Drain the snapshot + backlog of every subscription.
            for index in range(MAX_SUBSCRIPTIONS_PER_CONNECTION):
                message = socket.receive_json()
                self.assertEqual(message["type"], protocol.SERVER_SNAPSHOT)
                self.assertEqual(message["sessionId"], f"s{index}")
            socket.send_json(protocol.subscribe("one-too-many", 0))
            response = socket.receive_json()
            self.assertEqual(response["type"], protocol.SERVER_ERROR)
            self.assertEqual(response["code"], protocol.ERROR_BAD_MESSAGE)

    def test_non_ascii_token_is_rejected(self) -> None:
        with self.client.websocket_connect("/ws") as socket:
            socket.send_json(protocol.hello("令牌错误"))
            response = socket.receive_json()
            self.assertEqual(response["code"], protocol.ERROR_BAD_TOKEN)

    def test_same_length_wrong_token_is_rejected(self) -> None:
        wrong = "x" * len(self.token)
        self.assertNotEqual(wrong, self.token)
        with self.client.websocket_connect("/ws") as socket:
            socket.send_json(protocol.hello(wrong))
            response = socket.receive_json()
            self.assertEqual(response["code"], protocol.ERROR_BAD_TOKEN)

    def test_unsubscribe_delivers_no_further_event(self) -> None:
        store = self.app.state.store
        events = self.app.state.events
        store.upsert_session("s1", model="m1")
        events.publish("s1", "t1", protocol.EVENT_ASSISTANT_DELTA, {"text": "a"})

        with self.client.websocket_connect("/ws") as socket:
            socket.send_json(protocol.hello(self.token))
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_WELCOME)
            socket.send_json(protocol.subscribe("s1", 0))
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_SNAPSHOT)
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_EVENT)

            socket.send_json(protocol.unsubscribe("s1"))
            receipt = socket.receive_json()
            self.assertEqual(receipt["type"], protocol.SERVER_RECEIPT)
            self.assertEqual(receipt["status"], protocol.RECEIPT_ACCEPTED)

            # The event is published after the unsubscribe: it must not arrive.
            events.publish("s1", "t2", protocol.EVENT_ASSISTANT_DELTA, {"text": "late"})

            # Prove the socket is still alive: a prompt on another session works.
            socket.send_json(protocol.prompt("r1", "other", "hi"))
            seen: list[dict] = []
            for _ in range(10):
                message = socket.receive_json()
                if message["type"] == protocol.SERVER_EVENT:
                    seen.append(message)
                if any(
                    event["name"] == protocol.EVENT_TURN_END for event in seen
                ):
                    break
            self.assertTrue(seen)
            self.assertTrue(
                all(event["sessionId"] == "other" for event in seen),
                [event["sessionId"] for event in seen],
            )

    def test_two_subscribed_sessions_route_independently(self) -> None:
        store = self.app.state.store
        events = self.app.state.events
        store.upsert_session("alpha", model="m1")
        store.upsert_session("beta", model="m1")

        with self.client.websocket_connect("/ws") as socket:
            socket.send_json(protocol.hello(self.token))
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_WELCOME)
            socket.send_json(protocol.subscribe("alpha", 0))
            self.assertEqual(socket.receive_json()["sessionId"], "alpha")
            socket.send_json(protocol.subscribe("beta", 0))
            self.assertEqual(socket.receive_json()["sessionId"], "beta")

            events.publish("alpha", "t1", protocol.EVENT_ASSISTANT_DELTA, {"text": "a"})
            events.publish("beta", "t1", protocol.EVENT_ASSISTANT_DELTA, {"text": "b"})

            received: list[dict] = []
            for _ in range(2):
                message = socket.receive_json()
                self.assertEqual(message["type"], protocol.SERVER_EVENT)
                received.append(message)
            self.assertEqual(
                sorted(event["sessionId"] for event in received), ["alpha", "beta"]
            )

    def test_connection_cleanup_closes_every_stream(self) -> None:
        store = self.app.state.store
        events = self.app.state.events
        store.upsert_session("s1", model="m1")

        with self.client.websocket_connect("/ws") as socket:
            socket.send_json(protocol.hello(self.token))
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_WELCOME)
            socket.send_json(protocol.subscribe("s1", 0))
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_SNAPSHOT)

        # After the socket is gone, publishing must not raise anywhere.
        events.publish("s1", "t1", protocol.EVENT_ASSISTANT_DELTA, {"text": "a"})


class ConnectionUnitTest(unittest.TestCase):
    """``Connection`` level checks that need no socket."""

    def test_unsubscribe_closes_the_stream(self) -> None:
        delivered: list[dict] = []
        stream = _SessionStream(delivered.append)
        connection = Connection.__new__(Connection)
        connection.subscriptions = {"s1": stream}
        connection._unsubscribers = {"s1": lambda: None}

        self.assertTrue(connection.unsubscribe("s1"))
        self.assertEqual(connection.subscriptions, {})
        stream.offer({"seq": 1})
        self.assertEqual(delivered, [])

    def test_unsubscribe_unknown_session_is_a_no_op(self) -> None:
        connection = Connection.__new__(Connection)
        connection.subscriptions = {}
        connection._unsubscribers = {}
        self.assertFalse(connection.unsubscribe("nope"))


if __name__ == "__main__":
    unittest.main()
