"""Session checkpoint storage and HTTP endpoints (offline, temp daemons)."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from daemon import protocol
from daemon.server import MAX_CHECKPOINT_LABEL_LENGTH, create_app
from daemon.store import Store


class CheckpointStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(self.temp.name)

    def _event(self, seq: int, name: str, data: dict | None = None) -> dict:
        return protocol.event(seq, "t1", name, data or {})

    def test_create_list_and_get(self) -> None:
        self.store.upsert_session("s1", model="m1")
        first = self.store.create_checkpoint("s1", "first")
        assert first is not None
        self.assertEqual(first["label"], "first")
        self.assertEqual(first["lastSeq"], 0)
        self.assertEqual(first["stateVersion"], 0)
        self.assertIsInstance(first["createdAt"], float)

        self.store.append_event("s1", self._event(1, protocol.EVENT_ASSISTANT_DELTA))
        second = self.store.create_checkpoint("s1", "")
        assert second is not None
        self.assertEqual(second["lastSeq"], 1)
        self.assertEqual(second["label"], "")

        checkpoints = self.store.list_checkpoints("s1")
        self.assertEqual([item["id"] for item in checkpoints], [second["id"], first["id"]])
        self.assertEqual(self.store.get_checkpoint("s1", first["id"]), first)
        self.assertIsNone(self.store.get_checkpoint("s1", "missing"))
        self.assertIsNone(self.store.get_checkpoint("other", first["id"]))
        self.assertIsNone(self.store.create_checkpoint("missing"))

    def test_restore_rewinds_events_turns_approvals_and_config(self) -> None:
        self.store.upsert_session(
            "s1", model="m1", permission_mode="ask", mode="plan", title="Old"
        )
        self.store.append_event("s1", self._event(1, protocol.EVENT_ASSISTANT_DELTA))
        checkpoint = self.store.create_checkpoint("s1", "before")
        assert checkpoint is not None
        self.assertEqual(checkpoint["lastSeq"], 1)

        # Everything below happens after the snapshot and must be rewound.
        self.store.update_session_config(
            "s1",
            model="m2",
            permission_mode="auto",
            mode="normal",
            title="New",
            archived=True,
            model_set=True,
            permission_set=True,
            mode_set=True,
            title_set=True,
            archived_set=True,
        )
        self.store.append_event("s1", self._event(2, protocol.EVENT_ASSISTANT_DELTA))
        self.store.append_event("s1", self._event(3, protocol.EVENT_ASSISTANT_DELTA))
        later_turn = self.store.create_turn("s1", "r2", "later")
        self.store.create_approval("s1", "run_shell", {"command": "echo"})

        result = self.store.restore_checkpoint("s1", checkpoint["id"])
        assert result is not None
        self.assertEqual(result["checkpoint"], checkpoint)
        self.assertEqual(result["session"]["model"], "m1")
        self.assertEqual(result["session"]["permissionMode"], "ask")
        self.assertEqual(result["session"]["mode"], "plan")
        self.assertEqual(result["session"]["title"], "Old")
        self.assertFalse(result["session"]["archived"])
        self.assertEqual(result["session"]["stateVersion"], checkpoint["stateVersion"])

        session = self.store.get_session("s1")
        assert session is not None
        self.assertEqual(session["model"], "m1")
        self.assertEqual(session["permission_mode"], "ask")
        self.assertEqual(session["mode"], "plan")
        self.assertEqual(session["title"], "Old")
        self.assertFalse(session["archived"])
        self.assertEqual(session["state_version"], checkpoint["stateVersion"])

        self.assertEqual(self.store.last_seq("s1"), 1)
        self.assertEqual(
            [event["seq"] for event in self.store.list_events("s1")], [1]
        )
        self.assertIsNone(self.store.get_turn(later_turn["id"]))
        self.assertEqual(self.store.pending_approvals("s1"), [])

    def test_restore_unknown_session_or_checkpoint_is_none(self) -> None:
        self.store.upsert_session("s1")
        checkpoint = self.store.create_checkpoint("s1")
        assert checkpoint is not None
        self.assertIsNone(self.store.restore_checkpoint("s1", "missing"))
        self.assertIsNone(self.store.restore_checkpoint("missing", checkpoint["id"]))

    def test_delete_session_removes_checkpoints(self) -> None:
        self.store.upsert_session("s1")
        self.store.create_checkpoint("s1", "one")
        self.store.create_checkpoint("s1", "two")
        self.assertTrue(self.store.list_checkpoints("s1"))
        self.assertTrue(self.store.delete_session("s1"))
        self.assertEqual(self.store.list_checkpoints("s1"), [])
        with self.store._connection() as connection:
            count = connection.execute(
                "SELECT COUNT(*) FROM session_checkpoints WHERE session_id = ?",
                ("s1",),
            ).fetchone()[0]
        self.assertEqual(count, 0)


class CheckpointEndpointTest(unittest.TestCase):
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

    def _event(self, seq: int, name: str) -> dict:
        return protocol.event(seq, "t1", name, {"text": str(seq)})

    def _create(self, session_id: str = "s1", **body) -> dict:
        response = self.client.post(
            f"/api/sessions/{session_id}/checkpoints",
            json=body or None,
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["checkpoint"]

    def test_endpoints_require_token(self) -> None:
        self.store.upsert_session("s1")
        checkpoint = self.store.create_checkpoint("s1")
        assert checkpoint is not None
        url = "/api/sessions/s1/checkpoints"
        self.assertEqual(self.client.get(url).status_code, 401)
        self.assertEqual(
            self.client.get(url, headers={"X-PA-Token": "wrong"}).status_code, 401
        )
        self.assertEqual(self.client.post(url).status_code, 401)
        self.assertEqual(
            self.client.post(
                f"{url}/{checkpoint['id']}/restore"
            ).status_code,
            401,
        )
        self.assertEqual(
            self.client.post(
                f"{url}/{checkpoint['id']}/restore",
                headers={"X-PA-Token": "wrong"},
            ).status_code,
            401,
        )

    def test_create_and_list(self) -> None:
        self.store.upsert_session("s1", model="m1")
        first = self._create(label="first")
        self.assertEqual(first["label"], "first")
        self.assertEqual(first["lastSeq"], 0)
        self.assertEqual(first["stateVersion"], 0)
        second = self._create()
        self.assertEqual(second["label"], "")

        response = self.client.get(
            "/api/sessions/s1/checkpoints", headers=self.headers
        )
        self.assertEqual(response.status_code, 200)
        checkpoints = response.json()["checkpoints"]
        self.assertEqual([item["id"] for item in checkpoints], [second["id"], first["id"]])
        self.assertEqual(
            set(checkpoints[0]),
            {"id", "label", "lastSeq", "stateVersion", "createdAt"},
        )

    def test_create_rejects_bad_labels_and_unknown_session(self) -> None:
        self.store.upsert_session("s1")
        url = "/api/sessions/s1/checkpoints"
        for body in (
            {"label": "x" * (MAX_CHECKPOINT_LABEL_LENGTH + 1)},
            {"label": 5},
        ):
            with self.subTest(body=body):
                response = self.client.post(url, json=body, headers=self.headers)
                self.assertEqual(response.status_code, 400)
        response = self.client.post(
            "/api/sessions/missing/checkpoints", json={"label": "x"}, headers=self.headers
        )
        self.assertEqual(response.status_code, 404)
        response = self.client.get(
            "/api/sessions/missing/checkpoints", headers=self.headers
        )
        self.assertEqual(response.status_code, 404)

    def test_restore_rewinds_and_publishes_session_updated(self) -> None:
        self.store.upsert_session(
            "s1", model="m1", permission_mode="ask", mode="plan", title="Old"
        )
        self.store.append_event("s1", self._event(1, protocol.EVENT_ASSISTANT_DELTA))
        checkpoint = self._create(label="before")
        self.assertEqual(checkpoint["lastSeq"], 1)

        self.store.update_session_config(
            "s1",
            model="m2",
            permission_mode="auto",
            mode="normal",
            title="New",
            archived=True,
            model_set=True,
            permission_set=True,
            mode_set=True,
            title_set=True,
            archived_set=True,
        )
        self.store.append_event("s1", self._event(2, protocol.EVENT_ASSISTANT_DELTA))
        self.store.append_event("s1", self._event(3, protocol.EVENT_ASSISTANT_DELTA))
        later_turn = self.store.create_turn("s1", "r2", "later")
        self.store.create_approval("s1", "run_shell", {"command": "echo"})

        response = self.client.post(
            f"/api/sessions/s1/checkpoints/{checkpoint['id']}/restore",
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["restored"])
        self.assertEqual(body["checkpoint"]["id"], checkpoint["id"])
        session = body["session"]
        self.assertEqual(session["model"], "m1")
        self.assertEqual(session["permissionMode"], "ask")
        self.assertEqual(session["mode"], "plan")
        self.assertEqual(session["title"], "Old")
        self.assertFalse(session["archived"])

        # The published session.updated event bumps the version once.
        self.assertEqual(session["stateVersion"], checkpoint["stateVersion"] + 1)
        events = self.store.list_events("s1")
        self.assertEqual([event["seq"] for event in events], [1, 2])
        self.assertEqual(events[-1]["name"], protocol.EVENT_SESSION_UPDATED)
        self.assertIsNone(self.store.get_turn(later_turn["id"]))
        self.assertEqual(self.store.pending_approvals("s1"), [])

    def test_restore_rejects_wrong_session_and_unknown_ids(self) -> None:
        self.store.upsert_session("s1")
        self.store.upsert_session("s2")
        checkpoint = self._create()
        url = f"/api/sessions/s2/checkpoints/{checkpoint['id']}/restore"
        self.assertEqual(
            self.client.post(url, headers=self.headers).status_code, 404
        )
        self.assertEqual(
            self.client.post(
                "/api/sessions/s1/checkpoints/missing/restore",
                headers=self.headers,
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                "/api/sessions/missing/checkpoints/missing/restore",
                headers=self.headers,
            ).status_code,
            404,
        )

    def test_restore_conflicts_with_an_active_turn(self) -> None:
        self.store.upsert_session("s1")
        checkpoint = self._create()
        runtime = self.app.state.runtime
        entered = threading.Event()
        release = threading.Event()

        def fake_agent(text, **kwargs):
            entered.set()
            release.wait(2.0)
            return "done"

        with mock.patch("daemon.runtime.run_agent", side_effect=fake_agent):
            runtime.start_turn("s1", "r1", "hello")
            try:
                self.assertTrue(entered.wait(2))
                self.assertTrue(runtime.is_streaming("s1"))
                response = self.client.post(
                    f"/api/sessions/s1/checkpoints/{checkpoint['id']}/restore",
                    headers=self.headers,
                )
                self.assertEqual(response.status_code, 409)
            finally:
                release.set()
                deadline = time.monotonic() + 3
                while runtime.is_streaming("s1") and time.monotonic() < deadline:
                    time.sleep(0.01)
        self.assertFalse(runtime.is_streaming("s1"))

    def test_delete_session_removes_checkpoints(self) -> None:
        self.store.upsert_session("s1")
        self._create(label="one")
        self._create(label="two")
        response = self.client.delete("/api/sessions/s1", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.store.list_checkpoints("s1"), [])
        self.assertEqual(
            self.client.get(
                "/api/sessions/s1/checkpoints", headers=self.headers
            ).status_code,
            404,
        )


if __name__ == "__main__":
    unittest.main()
