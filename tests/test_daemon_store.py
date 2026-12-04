"""Offline tests for durable daemon storage, events, and thread approvals."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

from daemon import protocol
from daemon.approvals import ApprovalRegistry
from daemon.events import EventHub
from daemon.store import SessionNotFoundError, Store


class StoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name)

    def test_schema_path_and_wal(self) -> None:
        self.assertEqual(self.store.db_path, Path(self.temp.name) / "daemon" / "events.db")
        self.assertTrue(self.store.db_path.is_file())
        with self.store._connection() as connection:
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            tables = {
                row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        self.assertTrue({"sessions", "turns", "events", "approvals"} <= tables)

    def test_turn_lifecycle_and_missing_session(self) -> None:
        with self.assertRaises(SessionNotFoundError):
            self.store.create_turn("missing", "r0", "no")
        session = self.store.upsert_session("s1", model="m1", permission_mode="ask")
        self.assertEqual(session["model"], "m1")
        turn = self.store.create_turn("s1", "r1", "hello")
        self.assertEqual(self.store.active_turn("s1")["id"], turn["id"])
        self.store.finish_turn(turn["id"], "done", reply="world")
        finished = self.store.get_turn(turn["id"])
        self.assertEqual(finished["status"], "done")
        self.assertEqual(finished["reply"], "world")
        self.assertIsNone(self.store.active_turn("s1"))

    def test_events_are_replayed_after_sequence(self) -> None:
        self.store.upsert_session("s1")
        for seq in (1, 2, 3):
            self.store.append_event(
                "s1", protocol.event(seq, "t1", protocol.EVENT_ASSISTANT_DELTA, {"text": str(seq)})
            )
        events = self.store.list_events("s1", after_seq=1)
        self.assertEqual([event["seq"] for event in events], [2, 3])
        self.assertEqual(events[0]["data"], {"text": "2"})
        self.assertEqual(self.store.last_seq("s1"), 3)

    def test_approval_lifecycle(self) -> None:
        self.store.upsert_session("s1")
        approval = self.store.create_approval(
            "s1", "run_shell", {"command": "echo ok"}, {"message": "confirm"}
        )
        self.assertEqual(len(self.store.pending_approvals("s1")), 1)
        resolved = self.store.resolve_approval(approval["id"], protocol.APPROVAL_ALLOW_ONCE)
        self.assertEqual(resolved["decision"], protocol.APPROVAL_ALLOW_ONCE)
        self.assertEqual(self.store.pending_approvals(), [])


class EventHubTest(unittest.TestCase):
    def test_sequences_are_per_session_and_fanout_after_commit(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            store = Store(temp)
            hub = EventHub(store)
            store.upsert_session("a")
            store.upsert_session("b")
            seen: list[dict] = []

            def subscriber(event: dict) -> None:
                seen.append((event, store.list_events("a")))

            remove = hub.subscribe("a", subscriber)
            first = hub.publish("a", "ta", protocol.EVENT_TURN_START)
            second = hub.publish("a", "ta", protocol.EVENT_ASSISTANT_DELTA, {"text": "x"})
            other = hub.publish("b", "tb", protocol.EVENT_TURN_START)
            self.assertEqual((first["seq"], second["seq"], other["seq"]), (1, 2, 1))
            self.assertEqual([event["seq"] for event, _stored in seen], [1, 2])
            self.assertTrue(all(len(stored) == event["seq"] for event, stored in seen))
            remove()
            hub.publish("a", "ta", protocol.EVENT_TURN_END)
            self.assertEqual(len(seen), 2)
            self.assertEqual([event["seq"] for event in hub.replay("a", 1)], [2, 3])
            restarted = EventHub(store)
            self.assertEqual(restarted.publish("a", "ta2", protocol.EVENT_TURN_START)["seq"], 4)


class ApprovalRegistryTest(unittest.TestCase):
    def test_resolve_wakes_worker_with_decision(self) -> None:
        registry = ApprovalRegistry()
        item = registry.create("write_file", {"path": "x"})
        result: list[str] = []
        worker = threading.Thread(target=lambda: result.append(registry.wait(item.id, 2.0)))
        worker.start()
        deadline = time.monotonic() + 1
        while not registry.pending() and time.monotonic() < deadline:
            time.sleep(0.001)
        self.assertTrue(registry.resolve(item.id, protocol.APPROVAL_ALLOW_ALWAYS))
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result, [protocol.APPROVAL_ALLOW_ALWAYS])
        self.assertEqual(registry.pending(), [])

    def test_timeout_and_unknown_resolve_deny_safely(self) -> None:
        registry = ApprovalRegistry()
        item = registry.create("run_shell")
        started = time.monotonic()
        self.assertEqual(registry.wait(item.id, 0.02), protocol.APPROVAL_DENY)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertFalse(registry.resolve(item.id, protocol.APPROVAL_ALLOW_ONCE))
        self.assertEqual(registry.wait("missing", 0), protocol.APPROVAL_DENY)


if __name__ == "__main__":
    unittest.main()
