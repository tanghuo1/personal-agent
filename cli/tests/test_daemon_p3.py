"""P3-2 daemon: session title, archive, delete, and list filtering.

Offline only: temp dirs, no network, no Magpie. ``daemon.runtime.run_agent``
is patched with a fake that drives the real callback surface.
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
from daemon.server import MAX_SESSION_TITLE_LENGTH, create_app
from daemon.store import Store


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _old_schema_db(path: Path) -> None:
    """Create a database with the pre-P3-2 ``sessions`` shape.

    The table is written by hand so the migration is exercised against the
    exact schema an older build left behind (no ``title``, no ``archived``).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                model TEXT,
                permission_mode TEXT,
                mode TEXT NOT NULL DEFAULT 'normal',
                state_version INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL DEFAULT (0),
                updated_at REAL NOT NULL DEFAULT (0)
            );
            CREATE TABLE turns (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                request_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'running',
                prompt TEXT NOT NULL,
                reply TEXT,
                error TEXT,
                started_at REAL NOT NULL DEFAULT (0),
                finished_at REAL,
                UNIQUE(session_id, request_id),
                FOREIGN KEY(session_id) REFERENCES sessions(id)
            );
            CREATE TABLE events (
                session_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                turn_id TEXT NOT NULL,
                name TEXT NOT NULL,
                ts REAL NOT NULL,
                data TEXT NOT NULL,
                PRIMARY KEY(session_id, seq),
                FOREIGN KEY(session_id) REFERENCES sessions(id)
            );
            CREATE TABLE approvals (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                turn_id TEXT,
                tool TEXT NOT NULL,
                params TEXT NOT NULL DEFAULT '{}',
                denial TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'pending',
                decision TEXT,
                created_at REAL NOT NULL DEFAULT (0),
                resolved_at REAL,
                FOREIGN KEY(session_id) REFERENCES sessions(id)
            );
            INSERT INTO sessions(id, model, permission_mode, mode, state_version,
                                 created_at, updated_at)
            VALUES ('legacy', 'm1', 'ask', 'normal', 3, 100.0, 200.0);
            """
        )
        connection.commit()
    finally:
        connection.close()


class StoreMigrationTest(unittest.TestCase):
    """The schema migration must upgrade an existing database in place."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)

    def test_old_database_gains_title_and_archived(self) -> None:
        _old_schema_db(self.data_dir / "daemon" / "events.db")
        store = Store(self.data_dir)
        with store._connection() as connection:
            columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(sessions)").fetchall()
            }
        self.assertTrue({"title", "archived"} <= columns)

        session = store.get_session("legacy")
        assert session is not None
        self.assertEqual(session["model"], "m1")
        self.assertEqual(session["permission_mode"], "ask")
        self.assertEqual(session["state_version"], 3)
        self.assertIsNone(session["title"])
        self.assertFalse(session["archived"])

    def test_migration_is_idempotent(self) -> None:
        _old_schema_db(self.data_dir / "daemon" / "events.db")
        Store(self.data_dir)
        # A second Store opens the same file: the migration must not fail.
        store = Store(self.data_dir)
        with store._connection() as connection:
            columns = [
                row["name"]
                for row in connection.execute("PRAGMA table_info(sessions)").fetchall()
            ]
        self.assertEqual(len(columns), len(set(columns)))
        self.assertTrue({"title", "archived"} <= set(columns))
        # The legacy row survived the migration.
        self.assertIsNotNone(store.get_session("legacy"))

    def test_new_database_has_the_columns(self) -> None:
        store = Store(self.data_dir)
        with store._connection() as connection:
            columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(sessions)").fetchall()
            }
        self.assertTrue({"title", "archived"} <= columns)


class StoreSessionFieldsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name)

    def test_summary_exposes_title_and_archived(self) -> None:
        self.store.upsert_session("s1", model="m1")
        summary = self.store.session_summary("s1")
        assert summary is not None
        self.assertIn("title", summary)
        self.assertIn("archived", summary)
        self.assertIsNone(summary["title"])
        self.assertFalse(summary["archived"])

    def test_update_session_config_sets_title_and_archived(self) -> None:
        self.store.upsert_session("s1")
        summary = self.store.update_session_config(
            "s1", title="Renamed", archived=True, title_set=True, archived_set=True
        )
        assert summary is not None
        self.assertEqual(summary["title"], "Renamed")
        self.assertTrue(summary["archived"])

    def test_update_leaves_untouched_fields_alone(self) -> None:
        self.store.upsert_session("s1", model="m1", title="Keep", archived=True)
        self.store.update_session_config("s1", model="m2", model_set=True)
        session = self.store.get_session("s1")
        assert session is not None
        self.assertEqual(session["title"], "Keep")
        self.assertTrue(session["archived"])

    def test_upsert_keeps_title_and_archived_when_not_given(self) -> None:
        self.store.upsert_session("s1", title="Keep", archived=True)
        self.store.upsert_session("s1", model="m2")
        session = self.store.get_session("s1")
        assert session is not None
        self.assertEqual(session["title"], "Keep")
        self.assertTrue(session["archived"])

    def test_list_sessions_hides_archived_by_default(self) -> None:
        self.store.upsert_session("gone", title="Old", archived=True)
        self.store.upsert_session("live")
        self.assertEqual([s["id"] for s in self.store.list_sessions()], ["live"])
        self.assertEqual(
            [s["id"] for s in self.store.list_sessions(include_archived=True)],
            ["live", "gone"],
        )

    def test_delete_session_cascades(self) -> None:
        self.store.upsert_session("s1")
        turn = self.store.create_turn("s1", "r1", "hello")
        self.store.append_event(
            "s1", protocol.event(1, turn["id"], protocol.EVENT_ASSISTANT_DELTA, {"text": "x"})
        )
        self.store.create_approval("s1", "run_shell", {"command": "echo"})

        self.assertTrue(self.store.delete_session("s1"))
        self.assertIsNone(self.store.get_session("s1"))
        self.assertEqual(self.store.list_events("s1"), [])
        self.assertEqual(self.store.pending_approvals("s1"), [])
        self.assertIsNone(self.store.active_turn("s1"))
        self.assertFalse(self.store.delete_session("s1"))


class P3SessionApiTest(unittest.TestCase):
    """HTTP surface: rename, archive, delete, and the archived filter."""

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
        self.headers = {"X-PA-Token": self.token}
        self.store = self.app.state.store

    # -- rename / archive --------------------------------------------------

    def test_patch_renames_and_archives(self) -> None:
        self.store.upsert_session("s1", model="m1", permission_mode="ask")
        response = self.client.patch(
            "/api/sessions/s1",
            json={"title": "我的会话", "archived": True},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 200)
        session = response.json()["session"]
        self.assertEqual(session["title"], "我的会话")
        self.assertTrue(session["archived"])

        stored = self.store.get_session("s1")
        assert stored is not None
        self.assertEqual(stored["title"], "我的会话")
        self.assertTrue(stored["archived"])

    def test_patch_publishes_session_updated(self) -> None:
        self.store.upsert_session("s1")
        self.client.patch("/api/sessions/s1", json={"title": "T"}, headers=self.headers)
        events = self.store.list_events("s1")
        self.assertTrue(events)
        self.assertEqual(events[-1]["name"], protocol.EVENT_SESSION_UPDATED)
        self.assertEqual(events[-1]["data"]["title"], "T")
        self.assertIn("archived", events[-1]["data"])

    def test_patch_rejects_invalid_title_and_archived(self) -> None:
        self.store.upsert_session("s1")
        cases = [
            {"title": 5},
            {"title": "x" * (MAX_SESSION_TITLE_LENGTH + 1)},
            {"archived": "yes"},
            {"archived": 1},
            {"unknown": True},
        ]
        for body in cases:
            with self.subTest(body=body):
                response = self.client.patch(
                    "/api/sessions/s1", json=body, headers=self.headers
                )
                self.assertEqual(response.status_code, 400)
        # The rejected patches left the row untouched.
        session = self.store.get_session("s1")
        assert session is not None
        self.assertIsNone(session["title"])
        self.assertFalse(session["archived"])

    def test_patch_accepts_the_maximum_title_length(self) -> None:
        self.store.upsert_session("s1")
        title = "x" * MAX_SESSION_TITLE_LENGTH
        response = self.client.patch(
            "/api/sessions/s1", json={"title": title}, headers=self.headers
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["session"]["title"], title)

    def test_patch_title_only_leaves_the_config_alone(self) -> None:
        self.store.upsert_session("s1", model="m1", permission_mode="ask", mode="plan")
        response = self.client.patch(
            "/api/sessions/s1", json={"title": "T"}, headers=self.headers
        )
        self.assertEqual(response.status_code, 200)
        session = self.store.get_session("s1")
        assert session is not None
        self.assertEqual(session["model"], "m1")
        self.assertEqual(session["permission_mode"], "ask")
        self.assertEqual(session["mode"], "plan")

    # -- delete ------------------------------------------------------------

    def test_delete_requires_token(self) -> None:
        self.store.upsert_session("s1")
        self.assertEqual(self.client.delete("/api/sessions/s1").status_code, 401)
        self.assertEqual(
            self.client.delete(
                "/api/sessions/s1", headers={"X-PA-Token": "wrong"}
            ).status_code,
            401,
        )
        self.assertIsNotNone(self.store.get_session("s1"))

    def test_delete_unknown_session_is_404(self) -> None:
        response = self.client.delete("/api/sessions/missing", headers=self.headers)
        self.assertEqual(response.status_code, 404)

    def test_delete_rejects_invalid_session_id(self) -> None:
        # "con" is a reserved Windows device name: the id is rejected before
        # any path is touched.
        response = self.client.delete("/api/sessions/con", headers=self.headers)
        self.assertEqual(response.status_code, 400)

    def test_delete_removes_rows_and_history_directory(self) -> None:
        self.store.upsert_session("s1")
        turn = self.store.create_turn("s1", "r1", "hello")
        self.store.finish_turn(turn["id"], "done", reply="hi")
        self.store.append_event(
            "s1", protocol.event(1, turn["id"], protocol.EVENT_ASSISTANT_DELTA, {"text": "x"})
        )
        self.store.create_approval("s1", "run_shell", {"command": "echo"})

        history_dir = self.data_dir / "sessions" / "s1"
        history_dir.mkdir(parents=True, exist_ok=True)
        (history_dir / "history.json").write_text("[]", encoding="utf-8")

        response = self.client.delete("/api/sessions/s1", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"deleted": "s1"})

        self.assertIsNone(self.store.get_session("s1"))
        self.assertEqual(self.store.list_events("s1"), [])
        self.assertEqual(self.store.pending_approvals("s1"), [])
        self.assertIsNone(self.store.active_turn("s1"))
        self.assertFalse(history_dir.exists())

    def test_delete_keeps_the_sessions_root(self) -> None:
        self.store.upsert_session("s1")
        sessions_root = self.data_dir / "sessions"
        sessions_root.mkdir(parents=True, exist_ok=True)
        (sessions_root / "other").mkdir(exist_ok=True)
        response = self.client.delete("/api/sessions/s1", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(sessions_root.is_dir())
        self.assertTrue((sessions_root / "other").is_dir())

    def test_delete_conflicts_with_an_active_turn(self) -> None:
        self.store.upsert_session("s1")
        runtime = self.app.state.runtime
        entered = threading.Event()
        release = threading.Event()

        def fake_agent(text, **kwargs):
            entered.set()
            release.wait(2.0)
            return "done"

        with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
            turn = runtime.start_turn("s1", "r1", "hello")
            try:
                self.assertTrue(entered.wait(2))
                self.assertTrue(runtime.is_streaming("s1"))
                response = self.client.delete("/api/sessions/s1", headers=self.headers)
                self.assertEqual(response.status_code, 409)
                self.assertIn("error", response.json())
                # The session survived the refused delete.
                self.assertIsNotNone(self.store.get_session("s1"))
            finally:
                release.set()
                deadline = time.monotonic() + 3
                while runtime.is_streaming("s1") and time.monotonic() < deadline:
                    time.sleep(0.01)
            self.assertIsNotNone(turn)

    def test_delete_after_the_turn_finished_succeeds(self) -> None:
        self.store.upsert_session("s1")
        runtime = self.app.state.runtime

        def fake_agent(text, **kwargs):
            return "done"

        finished = threading.Event()

        def on_event(event: dict) -> None:
            if event.get("name") == protocol.EVENT_TURN_END:
                finished.set()

        unsubscribe = runtime.events.subscribe("s1", on_event)
        try:
            with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
                runtime.start_turn("s1", "r1", "hello")
                # 等确定事件：turn.end 发出前 _settle 已把会话从 _active 摘掉，
                # 不再用固定 3 秒轮询 is_streaming（慢 runner 上会超时）。
                self.assertTrue(finished.wait(10), "等待 turn.end 事件超时")
                self.assertFalse(runtime.is_streaming("s1"))
                response = self.client.delete("/api/sessions/s1", headers=self.headers)
        finally:
            unsubscribe()
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self.store.get_session("s1"))

    # -- list --------------------------------------------------------------

    def test_list_hides_archived_by_default(self) -> None:
        self.store.upsert_session("live", model="m1")
        self.store.upsert_session("archived", title="Old", archived=True)
        response = self.client.get("/api/sessions", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        sessions = response.json()["sessions"]
        self.assertEqual([item["id"] for item in sessions], ["live"])
        self.assertIsNone(sessions[0]["title"])
        self.assertFalse(sessions[0]["archived"])

    def test_list_with_include_archived(self) -> None:
        self.store.upsert_session("archived", title="Old", archived=True)
        self.store.upsert_session("live", model="m1")
        response = self.client.get(
            "/api/sessions?includeArchived=1", headers=self.headers
        )
        self.assertEqual(response.status_code, 200)
        sessions = response.json()["sessions"]
        self.assertEqual([item["id"] for item in sessions], ["live", "archived"])
        archived = [item for item in sessions if item["id"] == "archived"][0]
        self.assertEqual(archived["title"], "Old")
        self.assertTrue(archived["archived"])

    def test_list_requires_token(self) -> None:
        self.assertEqual(self.client.get("/api/sessions").status_code, 401)
        self.assertEqual(
            self.client.get("/api/sessions?includeArchived=1").status_code, 401
        )

    def test_archived_session_can_be_reactivated(self) -> None:
        self.store.upsert_session("s1", title="Old", archived=True)
        response = self.client.patch(
            "/api/sessions/s1", json={"archived": False}, headers=self.headers
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["session"]["archived"])
        listing = self.client.get("/api/sessions", headers=self.headers).json()
        self.assertEqual([item["id"] for item in listing["sessions"]], ["s1"])

    def test_include_archived_accepts_the_truthy_spellings(self) -> None:
        self.store.upsert_session("archived", title="Old", archived=True)
        for query in ("includeArchived=1", "includeArchived=true", "includeArchived=YES"):
            with self.subTest(query=query):
                response = self.client.get(f"/api/sessions?{query}", headers=self.headers)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    [item["id"] for item in response.json()["sessions"]], ["archived"]
                )

    def test_a_new_turn_keeps_the_title_and_the_archive_flag(self) -> None:
        self.store.upsert_session("s1", title="Keep", archived=True)
        runtime = self.app.state.runtime

        def fake_agent(text, **kwargs):
            return "done"

        with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
            runtime.start_turn("s1", "r1", "hello")
            deadline = time.monotonic() + 3
            while runtime.is_streaming("s1") and time.monotonic() < deadline:
                time.sleep(0.01)
        session = self.store.get_session("s1")
        assert session is not None
        self.assertEqual(session["title"], "Keep")
        self.assertTrue(session["archived"])

    def test_delete_clears_the_always_allowed_grants(self) -> None:
        self.store.upsert_session("s1")
        self.store.create_approval(
            "s1", "write_file", {}, {"needs_confirmation": True}, approval_id="a1"
        )
        self.store.resolve_approval("a1", protocol.APPROVAL_ALLOW_ALWAYS)
        self.assertTrue(self.store.is_tool_always_allowed("s1", "write_file"))
        response = self.client.delete("/api/sessions/s1", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.store.is_tool_always_allowed("s1", "write_file"))

    def test_delete_does_not_race_a_prompt_in_flight(self) -> None:
        """A delete that lands while a prompt is starting must not corrupt it.

        The prompt path holds the per-session turn lock from the moment it
        registers the session until the worker is done; the delete path takes
        the same lock, so one of the two must wait.
        """
        self.store.upsert_session("s1")
        runtime = self.app.state.runtime
        started = threading.Event()
        release = threading.Event()
        results: dict[str, int] = {}

        def fake_agent(text, **kwargs):
            started.set()
            release.wait(2.0)
            return "done"

        with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
            turn = runtime.start_turn("s1", "r1", "hello")
            self.assertTrue(started.wait(2))
            # The turn is active: the delete must be refused.
            response = self.client.delete("/api/sessions/s1", headers=self.headers)
            results["busy"] = response.status_code
            self.assertEqual(response.status_code, 409)
            release.set()
            deadline = time.monotonic() + 3
            while runtime.is_streaming("s1") and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertEqual(results["busy"], 409)
        # The refused delete left the session and its turn intact.
        self.assertIsNotNone(self.store.get_session("s1"))
        self.assertIsNotNone(self.store.get_turn(turn["id"]))

    def test_a_recreated_session_restarts_the_event_sequence(self) -> None:
        """A deleted session's events are gone, so the sequence starts over.

        The client dedups by ``(sessionId, seq)``: a recreated session that
        continued the old sequence would leave the client with a gap it
        never fills.
        """
        self.store.upsert_session("s1")
        self.app.state.events.publish(
            "s1", "t1", protocol.EVENT_ASSISTANT_DELTA, {"text": "old"}
        )
        self.assertEqual(self.app.state.events.last_seq("s1"), 1)

        response = self.client.delete("/api/sessions/s1", headers=self.headers)
        self.assertEqual(response.status_code, 200)

        self.store.upsert_session("s1")
        event = self.app.state.events.publish(
            "s1", "t2", protocol.EVENT_ASSISTANT_DELTA, {"text": "new"}
        )
        self.assertEqual(event["seq"], 1)
        self.assertEqual(self.app.state.events.last_seq("s1"), 1)


if __name__ == "__main__":
    unittest.main()
