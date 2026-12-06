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
from daemon.runtime import (
    BusyError,
    RequestConflictError,
    Runtime,
    request_fingerprint,
)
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

    def test_migration_adds_fingerprint_and_legacy_rows_stay_null(self) -> None:
        turn = self.store.create_turn("s1", "req-1", "hello")
        self.assertIsNone(turn["requestFingerprint"])
        connection = sqlite3.connect(self.store.db_path)
        try:
            connection.execute(
                "ALTER TABLE turns DROP COLUMN request_fingerprint"
            )
            connection.commit()
        finally:
            connection.close()

        # Reopening runs the idempotent migration twice over the same DB.
        migrated = Store(self.store.data_dir)
        Store(self.store.data_dir)
        with migrated._connection() as connection:
            columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(turns)").fetchall()
            }
        self.assertIn("request_fingerprint", columns)
        legacy = migrated.get_turn(turn["id"])
        assert legacy is not None
        self.assertIsNone(legacy["request_fingerprint"])

    def test_fingerprint_is_persisted_with_the_turn(self) -> None:
        fingerprint = request_fingerprint(
            "hello", mode="plan", model="m1", permission_mode="ask"
        )
        turn = self.store.create_turn(
            "s1", "req-1", "hello", request_fingerprint=fingerprint
        )
        self.assertEqual(turn["requestFingerprint"], fingerprint)
        stored = self.store.get_turn_by_request("s1", "req-1")
        assert stored is not None
        self.assertEqual(stored["request_fingerprint"], fingerprint)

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

    def test_duplicate_explicit_payload_is_idempotent(self) -> None:
        payload = {"mode": "plan", "model": "m1", "permission_mode": "ask"}
        with mock.patch(
            "daemon.runtime.run_agent", return_value="ok"
        ) as run_agent:
            first = self.runtime.start_turn("s1", "req-1", "hello", **payload)
            self._wait_for_idle()
            again = self.runtime.start_turn("s1", "req-1", "hello", **payload)
        self.assertEqual(again["id"], first["id"])
        run_agent.assert_called_once()
        self.assertEqual(len(self.store.list_turns("s1")), 1)

    def test_changed_payload_for_the_same_request_id_conflicts(self) -> None:
        payload = {"mode": "normal", "model": "m1", "permission_mode": "ask"}
        with mock.patch(
            "daemon.runtime.run_agent", return_value="ok"
        ) as run_agent:
            first = self.runtime.start_turn("s1", "req-1", "hello", **payload)
            self._wait_for_idle()
            variants = [
                # same requestId, one payload field changed each time.
                ("hello again", "normal", "m1", "ask"),
                ("hello", "plan", "m1", "ask"),
                ("hello", "normal", "m2", "ask"),
                ("hello", "normal", "m1", "auto"),
            ]
            for text, mode, model, permission in variants:
                with self.subTest(
                    text=text, mode=mode, model=model, permission=permission
                ):
                    with self.assertRaises(RequestConflictError):
                        self.runtime.start_turn(
                            "s1",
                            "req-1",
                            text,
                            mode=mode,
                            model=model,
                            permission_mode=permission,
                        )
        # The rejected variants never ran and never created a second turn.
        self.assertEqual(len(self.store.list_turns("s1")), 1)
        run_agent.assert_called_once()
        stored = self.store.get_turn_by_request("s1", "req-1")
        assert stored is not None
        self.assertEqual(stored["id"], first["id"])

    def test_legacy_turn_without_fingerprint_is_not_a_conflict(self) -> None:
        self.store.upsert_session("s1")
        legacy = self.store.create_turn("s1", "req-1", "old prompt")
        self.assertIsNone(legacy["requestFingerprint"])
        with mock.patch("daemon.runtime.run_agent") as run_agent:
            turn = self.runtime.start_turn("s1", "req-1", "new prompt")
        self.assertEqual(turn["id"], legacy["id"])
        run_agent.assert_not_called()
        self.assertEqual(len(self.store.list_turns("s1")), 1)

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


class PromptRequestConflictApiTest(unittest.TestCase):
    """The transport rejects a reused requestId with another payload."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="personal-agent-b07-conflict-")
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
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
        self.token = self.app.state.daemon.token
        self.store = self.app.state.store
        self.store.upsert_session("s1", model="m1", permission_mode="ask")

    def _seed_turn(self, text: str) -> dict:
        fingerprint = request_fingerprint(
            text, mode="normal", model="m1", permission_mode="ask"
        )
        return self.store.create_turn(
            "s1", "req-1", text, request_fingerprint=fingerprint
        )

    def _handshake(self, socket) -> None:
        hello = protocol.hello(self.token)
        hello.update(sessionId="s1", lastSeq=0)
        socket.send_json(hello)
        self.assertEqual(
            socket.receive_json()["type"], protocol.SERVER_WELCOME
        )
        snapshot = socket.receive_json()
        self.assertEqual(snapshot["type"], protocol.SERVER_SNAPSHOT)
        self.assertEqual(snapshot["sessionId"], "s1")

    def test_same_payload_resend_is_accepted_without_a_second_run(self) -> None:
        seeded = self._seed_turn("hello")
        frame = protocol.prompt(
            "req-1", "s1", "hello", mode="normal", permission="ask"
        )
        frame["model"] = "m1"
        with mock.patch("daemon.runtime.run_agent") as run_agent:
            with self.client.websocket_connect("/ws") as socket:
                self._handshake(socket)
                socket.send_json(frame)
                receipt = socket.receive_json()
                self.assertEqual(receipt["type"], protocol.SERVER_RECEIPT)
                self.assertEqual(receipt["status"], protocol.RECEIPT_ACCEPTED)
        run_agent.assert_not_called()
        self.assertEqual(
            [turn["id"] for turn in self.store.list_turns("s1")],
            [seeded["id"]],
        )

    def test_different_payload_is_rejected_with_request_id_reused(self) -> None:
        seeded = self._seed_turn("hello")
        frame = protocol.prompt(
            "req-1", "s1", "different text", mode="normal", permission="ask"
        )
        frame["model"] = "m1"
        with mock.patch("daemon.runtime.run_agent") as run_agent:
            with self.client.websocket_connect("/ws") as socket:
                self._handshake(socket)
                socket.send_json(frame)
                receipt = socket.receive_json()
                self.assertEqual(receipt["type"], protocol.SERVER_RECEIPT)
                self.assertEqual(receipt["requestId"], "req-1")
                self.assertEqual(receipt["status"], protocol.RECEIPT_REJECTED)
                self.assertIn("requestId", receipt["message"])
                error = socket.receive_json()
                self.assertEqual(error["type"], protocol.SERVER_ERROR)
                self.assertEqual(error["code"], protocol.ERROR_REQUEST_ID_REUSED)
                self.assertEqual(error["requestId"], "req-1")
        # The old run is not returned and nothing new is persisted or run.
        run_agent.assert_not_called()
        self.assertEqual(
            [turn["id"] for turn in self.store.list_turns("s1")],
            [seeded["id"]],
        )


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
        # The recovered row predates request fingerprints.
        self.assertFalse(run["fingerprintKnown"])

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

    def test_legacy_resend_returns_old_prompt_and_runs_mark_it(self) -> None:
        """A legacy row cannot be compared, so the resend is idempotent; the
        UI must be able to tell that the accepted run is an unverifiable
        legacy record instead of the newly typed text."""
        with mock.patch("daemon.runtime.run_agent") as run_agent:
            turn = self.app.state.runtime.start_turn(
                "s1", "req-1", "different text"
            )

        self.assertEqual(turn["id"], self.turn_id)
        self.assertEqual(turn["prompt"], "hello")
        run_agent.assert_not_called()
        runs = self.client.get(
            "/api/runs?sessionId=s1", headers=self.headers
        ).json()["runs"]
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["prompt"], "hello")
        self.assertFalse(runs[0]["fingerprintKnown"])

    def test_fingerprinted_turn_is_marked_known(self) -> None:
        store = self.app.state.daemon.store
        store.create_turn(
            "s1", "req-2", "new prompt", request_fingerprint="fingerprint"
        )

        runs = self.client.get(
            "/api/runs?sessionId=s1", headers=self.headers
        ).json()["runs"]
        by_request = {run["requestId"]: run for run in runs}
        self.assertFalse(by_request["req-1"]["fingerprintKnown"])
        self.assertTrue(by_request["req-2"]["fingerprintKnown"])


if __name__ == "__main__":  # pragma: no cover - manual run helper
    unittest.main()
