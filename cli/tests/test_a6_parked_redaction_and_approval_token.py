"""A6：待批准结果/通知/列表打码，以及审批前置步骤异常时令牌立即失效。"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from daemon import parked as parked_store
from daemon import parked_execute
from daemon.approvals import ApprovalRegistry
from daemon.events import EventHub
from daemon.runtime import Runtime
from daemon.server import create_app
from daemon.store import Store

_FAKE_API_KEY = "sk" + "-" + "A6fake" + "0" * 20
_FAKE_PASSWORD = "Pw" + "-" + "A6" + "9" * 12
_SECRET_TEXT = (
    f"token={_FAKE_API_KEY} PASSWORD={_FAKE_PASSWORD} "
    f"Authorization: Bearer {_FAKE_API_KEY}"
)

_PATCH = (
    "--- a/calc.py\n"
    "+++ b/calc.py\n"
    "@@ -1,1 +1,1 @@\n"
    "-x = 1\n"
    "+x = 2\n"
)


class ParkedResultRedactionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(
            prefix="a6-parked-", ignore_cleanup_errors=True
        )
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.data = self.root / "data"
        self.data.mkdir()
        patcher = mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.data),
                "NOTIFY_DESKTOP": "0",
                "PUSH_CHANNELS": "",
                "QUIET_HOURS": "",
            },
            clear=False,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.db_path = self.data / "daemon" / "events.db"

    def test_exception_result_redacted_in_db_notifications_and_list(self) -> None:
        app = create_app(
            {
                "data_dir": self.data,
                "web_dir": self.data / "missing-web",
                "schedule_tick_seconds": 3600,
                "mail_queue_tick_seconds": 3600,
            }
        )
        with TestClient(app) as client:
            headers = {"x-pa-token": app.state.daemon.token}
            row = parked_store.park_action(
                "calendar_add",
                {"title": "周会", "start": "2026-12-26 10:00"},
                db_path=self.db_path,
            )
            with mock.patch.object(
                parked_execute,
                "_run_handler",
                side_effect=RuntimeError(_SECRET_TEXT),
            ):
                outcome = parked_execute.execute_parked_row(
                    {"id": row["id"], "tool": "calendar_add", "params": {}},
                    db_path=self.db_path,
                )
            self.assertFalse(outcome["ok"])

            with sqlite3.connect(str(self.db_path)) as connection:
                stored = connection.execute(
                    "SELECT result FROM parked_actions WHERE id = ?",
                    (row["id"],),
                ).fetchone()[0]
            self.assertIn("执行异常", stored)
            self.assertNotIn(_FAKE_API_KEY, stored)
            self.assertNotIn(_FAKE_PASSWORD, stored)

            notices_response = client.get("/api/notifications", headers=headers)
            self.assertEqual(notices_response.status_code, 200, notices_response.text)
            notices = notices_response.json()["notifications"]
            matched = [
                item for item in notices
                if "calendar_add" in str(item.get("body", ""))
            ]
            self.assertTrue(matched, notices)
            self.assertNotIn(_FAKE_API_KEY, notices_response.text)
            self.assertNotIn(_FAKE_PASSWORD, notices_response.text)

            list_response = client.get("/api/parked", headers=headers)
            self.assertEqual(list_response.status_code, 200, list_response.text)
            self.assertNotIn(_FAKE_API_KEY, list_response.text)
            self.assertNotIn(_FAKE_PASSWORD, list_response.text)
            listed = [
                item for item in list_response.json()["parked"]
                if item["id"] == row["id"]
            ]
            self.assertEqual(len(listed), 1)
            self.assertIn("执行异常", listed[0]["result"])

    def test_list_endpoint_redacts_untrusted_stored_result(self) -> None:
        """即使库里已被外部/旧版本写入未打码文本，列表接口仍兜底打码。"""
        store_db = self.db_path
        row = parked_store.park_action(
            "calendar_add",
            {"title": "周会", "start": "2026-12-26 10:00"},
            db_path=store_db,
        )
        with sqlite3.connect(str(store_db)) as connection:
            connection.execute(
                "UPDATE parked_actions SET status = 'failed', result = ? WHERE id = ?",
                (_SECRET_TEXT, row["id"]),
            )
            connection.commit()
        app = create_app(
            {
                "data_dir": self.data,
                "web_dir": self.data / "missing-web",
                "schedule_tick_seconds": 3600,
                "mail_queue_tick_seconds": 3600,
            }
        )
        with TestClient(app) as client:
            response = client.get(
                "/api/parked", headers={"x-pa-token": app.state.daemon.token}
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn(_FAKE_API_KEY, response.text)
        self.assertNotIn(_FAKE_PASSWORD, response.text)


class ApprovalEarlyFailureTokenCleanupTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="a6-approval-")
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        self.store = Store(self.data_dir)
        self.store.upsert_session("s1", model="m")
        self.events = EventHub(self.store)
        self.approvals = ApprovalRegistry()
        self.runtime = Runtime(
            self.store,
            self.events,
            self.approvals,
            data_dir=self.data_dir,
            approval_timeout=1.0,
        )
        self.addCleanup(self.runtime.close)
        self.workspace = self.data_dir / "ws"
        self.workspace.mkdir()
        (self.workspace / "calc.py").write_text("x = 1\n", encoding="utf-8")
        ws_patch = mock.patch("agent.config.workspace_root", return_value=self.workspace)
        ws_patch.start()
        self.addCleanup(ws_patch.stop)

    def _active(self):
        import threading

        from daemon.runtime_helpers import ActiveTurn

        return ActiveTurn("turn-1", "req-1", "s1", threading.Event())

    def _binding_tokens(self) -> list[str]:
        from tools._patch_approval import _APPROVAL_BINDINGS, _APPROVAL_BINDINGS_LOCK

        with _APPROVAL_BINDINGS_LOCK:
            return list(_APPROVAL_BINDINGS.keys())

    def test_store_create_approval_failure_releases_token_immediately(self) -> None:
        active = self._active()
        with (
            mock.patch.object(
                self.store, "create_approval", side_effect=RuntimeError("db down")
            ),
            self.assertRaises(RuntimeError),
        ):
            self.runtime._approval(active, "apply_patch", {"patch": _PATCH}, {})

        self.assertEqual(self.approvals.pending(), [])
        self.assertEqual(self._binding_tokens(), [])

    def test_risk_failure_releases_token_and_clears_memory_entry(self) -> None:
        active = self._active()
        with (
            mock.patch.object(self.runtime, "_risk", side_effect=RuntimeError("risk boom")),
            self.assertRaises(RuntimeError),
        ):
            self.runtime._approval(active, "apply_patch", {"patch": _PATCH}, {})

        self.assertEqual(self.approvals.pending(), [])
        self.assertEqual(self._binding_tokens(), [])


if __name__ == "__main__":
    unittest.main()
