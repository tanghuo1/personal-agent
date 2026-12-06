"""P0 daemon tests: session listing, always-allowed persistence, concurrency.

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

from daemon import protocol
from daemon.approvals import ApprovalRegistry
from daemon.events import EventHub
from daemon.runtime import Runtime
from daemon.store import Store


class StoreSessionListingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name)

    def test_list_sessions_is_newest_updated_first(self) -> None:
        self.store.upsert_session("old", model="m1")
        self.store.upsert_session("new", model="m2")
        # A second upsert on "old" bumps its updated_at above "new".
        self.store.upsert_session("old", model="m1")
        sessions = self.store.list_sessions()
        self.assertEqual([session["id"] for session in sessions], ["old", "new"])
        self.assertGreater(sessions[0]["updated_at"], sessions[1]["updated_at"])

    def test_list_sessions_order_is_total_within_one_clock_tick(self) -> None:
        # Windows' clock resolution is coarse; the store must still order
        # sessions touched back to back deterministically.
        for index in range(5):
            self.store.upsert_session(f"s{index}")
        stamps = [session["updated_at"] for session in self.store.list_sessions()]
        self.assertEqual(len(set(stamps)), len(stamps))
        self.assertEqual(stamps, sorted(stamps, reverse=True))

    def test_list_sessions_exposes_protocol_fields(self) -> None:
        self.store.upsert_session("s1", model="m1", permission_mode="ask", mode="plan")
        session = self.store.list_sessions()[0]
        self.assertEqual(session["id"], "s1")
        self.assertEqual(session["model"], "m1")
        self.assertEqual(session["permission_mode"], "ask")
        self.assertEqual(session["mode"], "plan")
        self.assertIn("state_version", session)
        self.assertIn("created_at", session)
        self.assertIn("updated_at", session)

    def test_is_tool_always_allowed_only_for_allow_always(self) -> None:
        self.store.upsert_session("s1")
        self.assertFalse(self.store.is_tool_always_allowed("s1", "run_shell"))

        once = self.store.create_approval("s1", "run_shell", {"command": "echo"})
        self.store.resolve_approval(once["id"], protocol.APPROVAL_ALLOW_ONCE)
        self.assertFalse(self.store.is_tool_always_allowed("s1", "run_shell"))

        always = self.store.create_approval("s1", "run_shell", {"command": "echo"})
        self.store.resolve_approval(always["id"], protocol.APPROVAL_ALLOW_ALWAYS)
        self.assertTrue(self.store.is_tool_always_allowed("s1", "run_shell"))

        # Another tool in the same session is unaffected.
        self.assertFalse(self.store.is_tool_always_allowed("s1", "read_text_file"))
        # Another session is unaffected.
        self.store.upsert_session("s2")
        self.assertFalse(self.store.is_tool_always_allowed("s2", "run_shell"))


class ApprovalNeverPersistedTest(unittest.TestCase):
    """``allow_always`` is downgraded: one call only, the next call asks again."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        # Safety net: no test may reach a real model gateway.
        patcher = mock.patch("daemon.runtime.run_agent", side_effect=self._default_agent)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _default_agent(text, **kwargs):
        kwargs["callbacks"].fire_chunk(text)
        return text

    def _runtime(self, store: Store, events: EventHub) -> Runtime:
        return Runtime(
            store,
            events,
            ApprovalRegistry(),
            data_dir=self.data_dir,
            approval_timeout=5.0,
        )

    def test_allow_always_grants_one_call_and_next_call_asks_again(self) -> None:
        store = Store(self.data_dir)
        events = EventHub(store)
        runtime = self._runtime(store, events)
        self.addCleanup(runtime.close)

        decisions: list[str] = []

        def fake_agent(text, **kwargs):
            decisions.append(
                kwargs["approval_handler"](
                    "write_file", {"path": text}, {"message": "confirm"}
                )
            )
            return "done"

        with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
            turn = runtime.start_turn("s1", "r1", "notes.txt")
            approval = self._wait_for_approval(runtime)
            # The client says "always", but the daemon grants this call only.
            runtime.approvals.resolve(approval["id"], protocol.APPROVAL_ALLOW_ALWAYS)
            self._wait_for_turn(store, turn["id"])
            self._wait_for_idle(runtime, "s1")

        self.assertEqual(decisions, [protocol.APPROVAL_ALLOW_ONCE])
        self.assertFalse(store.is_tool_always_allowed("s1", "write_file"))

        # A brand new Runtime (fresh process) on the same DB must ask again.
        store2 = Store(self.data_dir)
        events2 = EventHub(store2)
        runtime2 = self._runtime(store2, events2)
        self.addCleanup(runtime2.close)

        decisions2: list[str] = []

        def fake_agent2(text, **kwargs):
            decisions2.append(
                kwargs["approval_handler"](
                    "write_file", {"path": text}, {"message": "confirm"}
                )
            )
            return "done"

        with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent2):
            turn2 = runtime2.start_turn("s1", "r2", "again.txt")
            approval2 = self._wait_for_approval(runtime2)
            self.assertNotEqual(approval2["id"], approval["id"])
            runtime2.approvals.resolve(approval2["id"], protocol.APPROVAL_ALLOW_ONCE)
            self._wait_for_turn(store2, turn2["id"])

        self.assertEqual(decisions2, [protocol.APPROVAL_ALLOW_ONCE])
        with store2._connection() as connection:
            rows = connection.execute(
                "SELECT decision FROM approvals WHERE session_id = 's1' ORDER BY created_at"
            ).fetchall()
        self.assertEqual(
            [row["decision"] for row in rows], [protocol.APPROVAL_ALLOW_ONCE] * 2
        )
        self.assertFalse(store2.is_tool_always_allowed("s1", "write_file"))

    def test_legacy_persisted_grant_is_ignored(self) -> None:
        store = Store(self.data_dir)
        store.upsert_session("s1", permission_mode="ask")
        legacy = store.create_approval("s1", "write_file", {"path": "old.txt"})
        store.resolve_approval(legacy["id"], protocol.APPROVAL_ALLOW_ALWAYS)
        self.assertTrue(store.is_tool_always_allowed("s1", "write_file"))

        events = EventHub(store)
        runtime = self._runtime(store, events)
        self.addCleanup(runtime.close)

        decisions: list[str] = []

        def fake_agent(text, **kwargs):
            decisions.append(
                kwargs["approval_handler"](
                    "write_file", {"path": text}, {"message": "confirm"}
                )
            )
            return "done"

        with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
            turn = runtime.start_turn("s1", "r1", "new.txt")
            approval = self._wait_for_approval(runtime)
            runtime.approvals.resolve(approval["id"], protocol.APPROVAL_ALLOW_ONCE)
            self._wait_for_turn(store, turn["id"])

        # The old grant neither answered the call nor survived the session.
        self.assertEqual(decisions, [protocol.APPROVAL_ALLOW_ONCE])
        self.assertFalse(store.is_tool_always_allowed("s1", "write_file"))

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
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if not runtime.is_streaming(session_id):
                lock = runtime._session_lock(session_id)
                if lock.acquire(blocking=False):
                    lock.release()
                    return
            time.sleep(0.005)
        raise AssertionError(f"session {session_id} did not become idle")

    @staticmethod
    def _wait_for_turn(store: Store, turn_id: str) -> dict:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            turn = store.get_turn(turn_id)
            if turn and turn["status"] != "running":
                return turn
            time.sleep(0.005)
        raise AssertionError(f"turn {turn_id} did not finish")


class ConcurrentSessionTest(unittest.TestCase):
    """Two sessions must run in parallel and keep their event streams apart."""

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
        # Safety net: no test may reach a real model gateway.
        patcher = mock.patch("daemon.runtime.run_agent", side_effect=self._default_agent)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _default_agent(text, **kwargs):
        kwargs["callbacks"].fire_chunk(text)
        return text

    def test_two_sessions_run_concurrently_with_isolated_streams(self) -> None:
        barrier = threading.Barrier(2, timeout=2.0)
        entered: list[str] = []
        lock = threading.Lock()

        def fake_agent(text, **kwargs):
            with lock:
                entered.append(text)
            # Both turns must be inside run_agent at the same time; a single
            # worker would deadlock here and the barrier would time out.
            barrier.wait()
            kwargs["callbacks"].fire_chunk(f"reply:{text}")
            return f"reply:{text}"

        with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
            first = self.runtime.start_turn("alpha", "r1", "one")
            second = self.runtime.start_turn("beta", "r2", "two")
            self._wait_for_turn(self.store, first["id"])
            self._wait_for_turn(self.store, second["id"])

        self.assertEqual(sorted(entered), ["one", "two"])

        alpha_events = self.events.replay("alpha", 0)
        beta_events = self.events.replay("beta", 0)
        self.assertTrue(alpha_events)
        self.assertTrue(beta_events)
        # Per-session sequence numbering stays independent and contiguous.
        self.assertEqual([event["seq"] for event in alpha_events], list(range(1, len(alpha_events) + 1)))
        self.assertEqual([event["seq"] for event in beta_events], list(range(1, len(beta_events) + 1)))
        # Every event carries its own session id.
        self.assertTrue(all(event["sessionId"] == "alpha" for event in alpha_events))
        self.assertTrue(all(event["sessionId"] == "beta" for event in beta_events))
        # No cross-session leakage.
        self.assertNotIn("beta", {event["sessionId"] for event in alpha_events})
        self.assertNotIn("alpha", {event["sessionId"] for event in beta_events})
        self.assertEqual(
            [event["data"]["text"] for event in alpha_events if event["name"] == protocol.EVENT_ASSISTANT_DONE],
            ["reply:one"],
        )
        self.assertEqual(
            [event["data"]["text"] for event in beta_events if event["name"] == protocol.EVENT_ASSISTANT_DONE],
            ["reply:two"],
        )

    @staticmethod
    def _wait_for_turn(store: Store, turn_id: str) -> dict:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            turn = store.get_turn(turn_id)
            if turn and turn["status"] != "running":
                return turn
            time.sleep(0.005)
        raise AssertionError(f"turn {turn_id} did not finish")


if __name__ == "__main__":
    unittest.main()
