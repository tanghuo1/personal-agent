"""H4 后端：四个只读面板接口的鉴权、参数透传与错误处理。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from daemon.server import create_app
from tools import briefing_tools, calendar_tools, mail_tools, watch_tools


class ReadonlyPanelsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="readonly-panels-")
        self.addCleanup(self.temp.cleanup)
        env = mock.patch.dict(
            os.environ,
            {"DATA_DIR": self.temp.name, "MAIL_ACCOUNTS": ""},
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        data_dir = Path(self.temp.name)
        self.app = create_app(
            {
                "data_dir": data_dir,
                "web_dir": data_dir / "missing-web",
            }
        )
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.token = self.app.state.daemon.token

    def auth(self) -> dict[str, str]:
        return {"x-pa-token": self.token}

    def test_today_returns_briefing_payload(self) -> None:
        payload = {
            "ok": True,
            "data": {
                "text": "今天是 2026-12-15\n没有待办",
                "date": "2026-12-15",
                "counts": {"todos": 0, "events": 0, "unread": 0},
            },
            "message": "今天 0 件待办、0 个会议、0 封未读",
        }
        with mock.patch.object(
            briefing_tools, "daily_briefing", return_value=payload
        ) as mocked:
            response = self.client.get("/api/today", headers=self.auth())
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body, payload)
        self.assertIn("text", body["data"])
        mocked.assert_called_once_with({})

    def test_inbox_without_token_is_unauthorized(self) -> None:
        with mock.patch.object(mail_tools, "mail_list") as mocked:
            response = self.client.get("/api/inbox")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"error": "unauthorized"})
        mocked.assert_not_called()

    def test_inbox_passes_limit_and_default_folder(self) -> None:
        payload = {
            "ok": True,
            "data": {"account": "test", "count": 0, "messages": []},
            "message": "已读取 0 封邮件",
        }
        with mock.patch.object(
            mail_tools, "mail_list", return_value=payload
        ) as mocked:
            response = self.client.get(
                "/api/inbox?limit=5", headers=self.auth()
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), payload)
        mocked.assert_called_once_with({"folder": "INBOX", "limit": 5})

    def test_calendar_passes_from_and_to(self) -> None:
        payload = {"ok": True, "data": {"count": 0, "events": []}, "message": "共 0 个日程"}
        with mock.patch.object(
            calendar_tools, "calendar_list", return_value=payload
        ) as mocked:
            response = self.client.get(
                "/api/calendar?from=2026-12-01&to=2026-12-31",
                headers=self.auth(),
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), payload)
        mocked.assert_called_once_with({"from": "2026-12-01", "to": "2026-12-31"})

    def test_watches_calls_watch_list(self) -> None:
        payload = {
            "ok": True,
            "data": {"count": 0, "watches": []},
            "message": "共 0 个监控项",
        }
        with mock.patch.object(
            watch_tools, "watch_list", return_value=payload
        ) as mocked:
            response = self.client.get("/api/watches", headers=self.auth())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), payload)
        mocked.assert_called_once_with({})

    def test_mail_read_passes_uid_folder_and_account(self) -> None:
        payload = {
            "ok": True,
            "data": {
                "account": "work",
                "folder": "INBOX",
                "uid": 42,
                "subject": "项目进度",
                "from": "alice@example.com",
                "to": "me@example.com",
                "date": "2026-12-15",
                "text": "请确认排期",
                "truncated": False,
            },
            "message": "已读取邮件 uid=42",
        }
        with mock.patch.object(
            mail_tools, "mail_read", return_value=payload
        ) as mocked:
            response = self.client.get(
                "/api/mail/read?uid=42&folder=INBOX&account=work",
                headers=self.auth(),
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), payload)
        mocked.assert_called_once_with(
            {"uid": 42, "folder": "INBOX", "account": "work"}
        )

    def test_mail_read_rejects_invalid_uid(self) -> None:
        with mock.patch.object(mail_tools, "mail_read") as mocked:
            response = self.client.get(
                "/api/mail/read?uid=abc", headers=self.auth()
            )
        self.assertEqual(response.status_code, 400)
        self.assertIn("uid", response.json().get("error", ""))
        mocked.assert_not_called()

    def test_mail_read_requires_token(self) -> None:
        with mock.patch.object(mail_tools, "mail_read") as mocked:
            response = self.client.get("/api/mail/read?uid=42")
        self.assertEqual(response.status_code, 401)
        mocked.assert_not_called()

    def test_tool_exception_returns_readable_500(self) -> None:
        with mock.patch.object(
            briefing_tools, "daily_briefing", side_effect=RuntimeError("早报数据损坏")
        ):
            response = self.client.get("/api/today", headers=self.auth())
        self.assertEqual(response.status_code, 500)
        body = response.json()
        self.assertIsInstance(body.get("error"), str)
        self.assertIn("早报数据损坏", body["error"])


if __name__ == "__main__":
    unittest.main()
