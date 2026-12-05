"""P3-4 daemon recovery: turns left running by a dead process.

Offline only: temp dirs, no network, no Magpie, no agent turn is executed.
The scenarios only write turn rows by hand and then open a fresh
``Daemon``/``Store`` over the same data directory.
"""

from __future__ import annotations

import logging
import sqlite3
import tempfile
import unittest
from pathlib import Path

from daemon.server import Daemon, DaemonConfig
from daemon.store import RECOVERY_ERROR_MESSAGE, STATUS_OUTCOME_UNKNOWN, Store


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _insert_turn(
    db_path: Path,
    session_id: str,
    request_id: str,
    *,
    status: str = "running",
    reply: str | None = None,
    error: str | None = None,
    finished_at: float | None = None,
    turn_id: str | None = None,
) -> str:
    """Write one turn row straight into the database.

    The row is written by hand so the test controls the exact state a dead
    daemon leaves behind, including a ``finished_at`` stamp that recovery
    must not touch.
    """
    identifier = turn_id or f"turn-{request_id}"
    connection = sqlite3.connect(db_path)
    try:
        connection.execute(
            """
            INSERT INTO turns(id, session_id, request_id, status, prompt, reply,
                error, started_at, finished_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                identifier,
                session_id,
                request_id,
                status,
                "hello",
                reply,
                error,
                1000.0,
                finished_at,
            ),
        )
        connection.commit()
    finally:
        connection.close()
    return identifier


def _turn_row(db_path: Path, turn_id: str) -> dict:
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    try:
        row = connection.execute(
            "SELECT * FROM turns WHERE id = ?", (turn_id,)
        ).fetchone()
    finally:
        connection.close()
    assert row is not None
    return dict(row)


# ---------------------------------------------------------------------------
# tests
# ---------------------------------------------------------------------------


class StoreRecoveryTest(unittest.TestCase):
    """``Store.recover_running_turns`` closes the turns a dead daemon left."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        self.store = Store(self.data_dir)
        self.db_path = self.store.db_path
        self.store.upsert_session("s1")

    def test_running_turn_becomes_outcome_unknown(self) -> None:
        turn_id = _insert_turn(self.db_path, "s1", "r1")
        recovered = self.store.recover_running_turns()
        self.assertEqual(recovered, 1)
        row = _turn_row(self.db_path, turn_id)
        self.assertEqual(row["status"], STATUS_OUTCOME_UNKNOWN)
        self.assertEqual(row["error"], RECOVERY_ERROR_MESSAGE)
        self.assertEqual(row["error"], "daemon restarted before this turn finished")
        self.assertIsNotNone(row["finished_at"])

    def test_finished_turn_is_untouched(self) -> None:
        turn_id = _insert_turn(
            self.db_path,
            "s1",
            "r1",
            status="done",
            reply="hi there",
            finished_at=1234.5,
        )
        recovered = self.store.recover_running_turns()
        self.assertEqual(recovered, 0)
        row = _turn_row(self.db_path, turn_id)
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["reply"], "hi there")
        self.assertIsNone(row["error"])
        self.assertEqual(row["finished_at"], 1234.5)

    def test_two_running_turns_are_recovered(self) -> None:
        self.store.upsert_session("s2")
        first = _insert_turn(self.db_path, "s1", "r1")
        second = _insert_turn(self.db_path, "s2", "r2")
        recovered = self.store.recover_running_turns()
        self.assertEqual(recovered, 2)
        for turn_id in (first, second):
            row = _turn_row(self.db_path, turn_id)
            self.assertEqual(row["status"], STATUS_OUTCOME_UNKNOWN)
            self.assertEqual(row["error"], RECOVERY_ERROR_MESSAGE)

    def test_second_call_is_idempotent(self) -> None:
        turn_id = _insert_turn(self.db_path, "s1", "r1")
        self.assertEqual(self.store.recover_running_turns(), 1)
        first = _turn_row(self.db_path, turn_id)
        self.assertEqual(self.store.recover_running_turns(), 0)
        second = _turn_row(self.db_path, turn_id)
        self.assertEqual(first["status"], second["status"])
        self.assertEqual(first["error"], second["error"])
        # The stamp of a recovered turn must not move on a second pass.
        self.assertEqual(first["finished_at"], second["finished_at"])

    def test_recovery_covers_every_session(self) -> None:
        """One session's recovery does not disturb another session's turns."""
        self.store.upsert_session("s2")
        running = _insert_turn(self.db_path, "s1", "r1")
        finished = _insert_turn(
            self.db_path, "s2", "r2", status="done", reply="ok", finished_at=99.0
        )
        self.assertEqual(self.store.recover_running_turns(), 1)
        self.assertEqual(
            _turn_row(self.db_path, running)["status"], STATUS_OUTCOME_UNKNOWN
        )
        untouched = _turn_row(self.db_path, finished)
        self.assertEqual(untouched["status"], "done")
        self.assertEqual(untouched["reply"], "ok")
        self.assertEqual(untouched["finished_at"], 99.0)

    def test_active_turn_is_gone_after_recovery(self) -> None:
        """A recovered turn no longer blocks the session."""
        _insert_turn(self.db_path, "s1", "r1")
        self.assertIsNotNone(self.store.active_turn("s1"))
        self.store.recover_running_turns()
        self.assertIsNone(self.store.active_turn("s1"))


class DaemonStartupRecoveryTest(unittest.TestCase):
    """``Daemon.__init__`` recovers the turns of a previous process."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)

    def _daemon(self) -> Daemon:
        daemon = Daemon(DaemonConfig(data_dir=self.data_dir))
        self.addCleanup(daemon.close)
        return daemon

    def test_startup_recovers_running_turn(self) -> None:
        store = Store(self.data_dir)
        store.upsert_session("s1")
        running = _insert_turn(store.db_path, "s1", "r1")
        finished = _insert_turn(
            store.db_path, "s1", "r2", status="done", reply="done", finished_at=42.0
        )

        daemon = self._daemon()
        self.assertEqual(daemon.recovered_turns, 1)
        running_row = _turn_row(store.db_path, running)
        self.assertEqual(running_row["status"], STATUS_OUTCOME_UNKNOWN)
        self.assertEqual(running_row["error"], RECOVERY_ERROR_MESSAGE)
        self.assertIsNotNone(running_row["finished_at"])
        finished_row = _turn_row(store.db_path, finished)
        self.assertEqual(finished_row["status"], "done")
        self.assertEqual(finished_row["reply"], "done")
        self.assertEqual(finished_row["finished_at"], 42.0)

    def test_startup_without_running_turns_recovers_nothing(self) -> None:
        store = Store(self.data_dir)
        store.upsert_session("s1")
        _insert_turn(store.db_path, "s1", "r1", status="done", reply="ok", finished_at=7.0)
        daemon = self._daemon()
        self.assertEqual(daemon.recovered_turns, 0)

    def test_recovery_is_logged(self) -> None:
        store = Store(self.data_dir)
        store.upsert_session("s1")
        _insert_turn(store.db_path, "s1", "r1")
        with self.assertLogs("daemon.server", level=logging.WARNING) as captured:
            self._daemon()
        self.assertTrue(
            any("Recovered 1 turn" in message for message in captured.output),
            captured.output,
        )

    def test_two_running_turns_across_sessions(self) -> None:
        store = Store(self.data_dir)
        store.upsert_session("s1")
        store.upsert_session("s2")
        first = _insert_turn(store.db_path, "s1", "r1")
        second = _insert_turn(store.db_path, "s2", "r2")
        daemon = self._daemon()
        self.assertEqual(daemon.recovered_turns, 2)
        for turn_id in (first, second):
            self.assertEqual(
                _turn_row(store.db_path, turn_id)["status"], STATUS_OUTCOME_UNKNOWN
            )

    def test_second_daemon_over_same_dir_is_a_no_op(self) -> None:
        store = Store(self.data_dir)
        store.upsert_session("s1")
        turn_id = _insert_turn(store.db_path, "s1", "r1")
        first = self._daemon()
        self.assertEqual(first.recovered_turns, 1)
        settled = _turn_row(store.db_path, turn_id)
        second = self._daemon()
        self.assertEqual(second.recovered_turns, 0)
        again = _turn_row(store.db_path, turn_id)
        self.assertEqual(again["status"], STATUS_OUTCOME_UNKNOWN)
        self.assertEqual(again["error"], settled["error"])
        self.assertEqual(again["finished_at"], settled["finished_at"])

    def test_session_is_free_to_run_a_new_turn(self) -> None:
        """After recovery the session accepts a new turn."""
        store = Store(self.data_dir)
        store.upsert_session("s1")
        _insert_turn(store.db_path, "s1", "r1")
        daemon = self._daemon()
        self.assertIsNone(daemon.store.active_turn("s1"))
        turn = daemon.store.create_turn("s1", "r2", "again")
        self.assertEqual(turn["status"], "running")
        self.assertEqual(daemon.store.active_turn("s1")["id"], turn["id"])


if __name__ == "__main__":  # pragma: no cover - manual run helper
    unittest.main()
