"""B07: request dedupe, unknown outcomes, and safe retry primitives.

Offline only: temp dirs, fake ``run_agent``, no model/search/MCP calls.
"""

from __future__ import annotations

import sqlite3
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
from daemon.runtime import BusyError, Runtime
from daemon.server import create_app
from daemon.store import RECOVERY_ERROR_MESSAGE, STATUS_OUTCOME_UNKNOWN, Store


def _insert_running_turn(
    db_path: Path,
    session_id: str,
    request_id: str,
    *,
    error: str | None = None,
    turn_id: str | None = None,
) -> str:
    """Write the exact row a process killed mid-turn leaves behind."""
    identifier = turn_id or f"turn-{request_id}"
    connection = sqlite3.connect(db_path)
    try:
        connection.execute(
            """
            INSERT INTO turns(id, session_id, request_id, status, prompt, error,
                started_at)
            VALUES (?, ?, ?, 'running', 'hello', ?, 1000.0)
            """,
            (identifier, session_id, request_id, error),
        )
        connection.commit()
    finally:
        connection.close()
    return identifier


class StoreRequestLookupTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="personal-agent-b07-store-")
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name)
        self.store.upsert_session("s1")
        self.store.upsert_session("s2")

    def test_get_turn_by_request_returns_the_existing_turn(self) -> None:
        turn = self.store.create_turn("s1", "req-1", "hello")

        found = self.store.get_turn_by_request("s1", "req-1")
        self.assertIsNotNone(found)
        self.assertEqual(found["id"], turn["id"])
        self.assertEqual(found["requestId"], "req-1")
        self.assertIsNone(self.store.get_turn_by_request("s1", "req-2"))
        self.assertIsNone(self.store.get_turn_by_request("s2", "req-1"))

    def test_unique_constraint_still_rejects_a_second_row(self) -> None:
        self.store.create_turn("s1", "req-1", "hello")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.create_turn("s1", "req-1", "hello again")

    def test_recovery_marks_outcome_unknown_and_keeps_existing_error(self) -> None:
        missing = _insert_running_turn(self.store.db_path, "s1", "r1")
        detailed = _insert_running_turn(
            self.store.db_path,
            "s1",
            "r2",
            error="tool crashed after writing the file",
        )

        self.assertEqual(self.store.recover_running_turns(), 2)

        missing_row = self.store.get_turn(missing)
        assert missing_row is not None
        self.assertEqual(missing_row["status"], STATUS_OUTCOME_UNKNOWN)
        self.assertEqual(missing_row["error"], RECOVERY_ERROR_MESSAGE)
        self.assertIsNotNone(missing_row["finished_at"])

        detailed_row = self.store.get_turn(detailed)
        assert detailed_row is not None
        self.assertEqual(detailed_row["status"], STATUS_OUTCOME_UNKNOWN)
        self.assertEqual(
            detailed_row["error"], "tool crashed after writing the file"
        )
        self.assertIsNotNone(detailed_row["finished_at"])
        self.assertIsNone(self.store.active_turn("s1"))


class RuntimeRequestDedupeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="personal-agent-b07-runtime-")
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        self.store = Store(self.data_dir)
        self.events = EventHub(self.store)
        self.runtime = Runtime(
            self.store,
            self.events,
            ApprovalRegistry(),
            data_dir=self.data_dir,
            approval_timeout=1.0,
        )
        self.addCleanup(self.runtime.close)

    def _wait_for_idle(self, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while self.runtime.is_streaming("s1") and time.monotonic() < deadline:
            time.sleep(0.01)

    def test_duplicate_request_while_running_returns_same_turn(self) -> None:
        calls: list[str] = []
        entered = threading.Event()
        release = threading.Event()

        def fake_agent(text, **kwargs):
            calls.append(text)
            entered.set()
            release.wait(5.0)
            return "ok"

        with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
            first = self.runtime.start_turn("s1", "req-1", "hello")
            self.assertTrue(entered.wait(2.0))

            duplicate = self.runtime.start_turn("s1", "req-1", "hello")
            self.assertEqual(duplicate["id"], first["id"])

            release.set()
            self._wait_for_idle()

            # After completion the same request id is still the same turn:
            # an idempotent resend must not run the model or tools again.
            again = self.runtime.start_turn("s1", "req-1", "hello")

        self.assertEqual(again["id"], first["id"])
        self.assertEqual(calls, ["hello"])
        self.assertEqual(len(self.store.list_turns("s1")), 1)
        starts = [
            event
            for event in self.store.list_events("s1")
            if event["name"] == protocol.EVENT_TURN_START
        ]
        self.assertEqual(len(starts), 1)

    def test_different_request_id_still_rejects_a_busy_session(self) -> None:
        entered = threading.Event()
        release = threading.Event()

        def fake_agent(text, **kwargs):
            entered.set()
            release.wait(5.0)
            return "ok"

        with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
            self.runtime.start_turn("s1", "req-1", "hello")
            self.assertTrue(entered.wait(2.0))
            try:
                with self.assertRaises(BusyError):
                    self.runtime.start_turn("s1", "req-2", "hello again")
            finally:
                release.set()
                self._wait_for_idle()

        self.assertEqual(len(self.store.list_turns("s1")), 1)


class OutcomeUnknownRunsApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="personal-agent-b07-api-")
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        store = Store(self.data_dir)
        store.upsert_session("s1")
        self.turn_id = _insert_running_turn(store.db_path, "s1", "req-1")

        self.app = create_app(
            {
                "data_dir": self.data_dir,
                "approval_timeout": 0.2,
                "web_dir": self.data_dir / "missing-web",
            }
        )
        self.client = TestClient(self.app)
        self.addCleanup(self.app.state.daemon.close)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.headers = {"X-PA-Token": self.app.state.daemon.token}

    def test_runs_endpoint_exposes_outcome_unknown(self) -> None:
        response = self.client.get("/api/runs?sessionId=s1", headers=self.headers)

        self.assertEqual(response.status_code, 200)
        runs = response.json()["runs"]
        self.assertEqual(len(runs), 1)
        run = runs[0]
        self.assertEqual(run["id"], self.turn_id)
        self.assertEqual(run["status"], STATUS_OUTCOME_UNKNOWN)
        self.assertEqual(run["error"], RECOVERY_ERROR_MESSAGE)
        self.assertIsNone(run["reply"])
        self.assertIsNotNone(run["finishedAt"])

        # Recovery closes the row without replaying it: no new events and no
        # extra turn rows were created by the restart.
        daemon = self.app.state.daemon
        self.assertIsNone(daemon.store.active_turn("s1"))
        self.assertEqual(daemon.store.list_events("s1"), [])
        self.assertEqual(len(daemon.store.list_turns("s1")), 1)

    def test_duplicate_after_recovery_is_not_replayed(self) -> None:
        """A client resending the same request id gets the unknown turn back."""
        with mock.patch("daemon.runtime.run_agent") as run_agent:
            turn = self.app.state.runtime.start_turn("s1", "req-1", "hello")

        self.assertEqual(turn["id"], self.turn_id)
        self.assertEqual(turn["status"], STATUS_OUTCOME_UNKNOWN)
        run_agent.assert_not_called()
        self.assertEqual(len(self.app.state.daemon.store.list_turns("s1")), 1)


if __name__ == "__main__":  # pragma: no cover - manual run helper
    unittest.main()
