"""GET /api/sessions active-turn progress payload.

Covers a running turn (tool name/count/timestamps), sessions without a running
turn (``active: null``), and active turns whose events are missing (degrade to
``currentTool=None`` / ``toolCount=0``).
"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from daemon.server import create_app


class SessionActiveProgressTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        data_dir = Path(self.temp.name)
        self.app = create_app(
            {"data_dir": data_dir, "web_dir": data_dir / "missing-web"}
        )
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.daemon = self.app.state.daemon
        self.store = self.app.state.store
        self.headers = {"X-PA-Token": self.daemon.token}

        self.store.upsert_session("s1", model="m1")
        self.store.upsert_session("s2", model="m2")
        self.store.upsert_session("s3", model="m3")

    def _sessions(self) -> dict[str, dict]:
        response = self.client.get("/api/sessions", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        return {item["id"]: item for item in response.json()["sessions"]}

    def _seed_turn(
        self,
        session_id: str,
        turn_id: str,
        request_id: str,
        *,
        started_at: float,
        with_events: bool,
    ) -> None:
        self.store.create_turn(
            session_id, request_id, text=f"prompt {turn_id}", turn_id=turn_id
        )
        with self.store._connection() as connection:  # noqa: SLF001 - test seeding
            connection.execute(
                "UPDATE turns SET started_at = ? WHERE id = ?",
                (started_at, turn_id),
            )
        if not with_events:
            return
        self.store.append_event(
            session_id,
            {
                "type": "event",
                "turnId": turn_id,
                "name": "tool_start",
                "ts": started_at + 1,
                "data": {"name": "read_file", "params": {"path": "a.txt"}},
            },
        )
        self.store.append_event(
            session_id,
            {
                "type": "event",
                "turnId": turn_id,
                "name": "tool_start",
                "ts": started_at + 2,
                "data": {"name": "run_shell", "params": {"command": "dir"}},
            },
        )
        self.store.append_event(
            session_id,
            {
                "type": "event",
                "turnId": turn_id,
                "name": "assistant.delta",
                "ts": started_at + 3,
                "data": {"text": "working"},
            },
        )

    def test_active_turn_payload_includes_tool_progress(self) -> None:
        started_at = time.time() - 12.5
        self._seed_turn(
            "s1",
            "t1",
            "req-1",
            started_at=started_at,
            with_events=True,
        )
        snapshot = [
            {"sessionId": "s1", "turnId": "t1", "requestId": "req-1"},
        ]
        with mock.patch.object(
            self.daemon.runtime,
            "active_turn_snapshots",
            return_value=snapshot,
        ):
            sessions = self._sessions()

        active = sessions["s1"]["active"]
        self.assertIsNotNone(active)
        self.assertEqual(active["turnId"], "t1")
        self.assertEqual(active["requestId"], "req-1")
        self.assertEqual(active["status"], "running")
        self.assertAlmostEqual(active["startedAt"], started_at, places=3)
        self.assertGreaterEqual(active["elapsedMs"], 12_000)
        self.assertLess(active["elapsedMs"], 20_000)
        self.assertEqual(active["currentTool"], "run_shell")
        self.assertEqual(active["toolCount"], 2)
        self.assertAlmostEqual(active["lastEventAt"], started_at + 3, places=3)
        # 没有在跑回合的会话必须是 null。
        self.assertIsNone(sessions["s2"]["active"])
        self.assertIsNone(sessions["s3"]["active"])

    def test_no_active_turns_returns_null_for_every_session(self) -> None:
        with mock.patch.object(
            self.daemon.runtime, "active_turn_snapshots", return_value=[]
        ):
            sessions = self._sessions()

        self.assertEqual(set(sessions), {"s1", "s2", "s3"})
        self.assertTrue(all(item["active"] is None for item in sessions.values()))

    def test_active_turn_without_events_degrades_to_empty_progress(self) -> None:
        started_at = time.time() - 2.0
        self._seed_turn(
            "s3",
            "t3",
            "req-3",
            started_at=started_at,
            with_events=False,
        )
        snapshot = [
            {"sessionId": "s3", "turnId": "t3", "requestId": "req-3"},
        ]
        with mock.patch.object(
            self.daemon.runtime,
            "active_turn_snapshots",
            return_value=snapshot,
        ):
            sessions = self._sessions()

        active = sessions["s3"]["active"]
        self.assertIsNotNone(active)
        self.assertEqual(active["turnId"], "t3")
        self.assertIsNone(active["currentTool"])
        self.assertEqual(active["toolCount"], 0)
        self.assertIsNone(active["lastEventAt"])
        self.assertAlmostEqual(active["startedAt"], started_at, places=3)
        self.assertGreaterEqual(active["elapsedMs"], 0)
        self.assertIsNone(sessions["s1"]["active"])


if __name__ == "__main__":
    unittest.main()