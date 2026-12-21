"""C2：auto 模式自动发信至少留 30 秒撤回时间；CLI auto 必须确认且不支持撤回窗口。"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import time
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

import agent.graph  # noqa: F401,E402  按生产入口顺序先导入 graph
from agent import config, memory as agent_memory  # noqa: E402
from daemon import mail_queue, notifications  # noqa: E402
from daemon import runtime_state  # noqa: E402
from daemon.server import create_app  # noqa: E402
from tools import mail_tools, registry  # noqa: E402

ACCOUNT = {
    "name": "qq",
    "imap_host": "imap.qq.com",
    "imap_port": 993,
    "smtp_host": "smtp.qq.com",
    "smtp_port": 465,
    "user": "tester@qq.com",
    "pass": "secret-value",
    "ssl": True,
}


class FakeSMTP:
    def __init__(self) -> None:
        self.sent: list[EmailMessage] = []

    def login(self, user, credential):
        return ("235", b"authenticated")

    def send_message(self, message):
        self.sent.append(message)
        return {}

    def quit(self):
        return ("221", [b"bye"])

    def close(self):
        pass


class _C2Case(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="c2-auto-mail-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data_dir = self.root / "data"
        env = {
            "DATA_DIR": str(self.data_dir),
            "MAIL_ACCOUNTS": json.dumps([ACCOUNT], ensure_ascii=False),
            "MAIL_SEND_DELAY_SECONDS": "",
            "PERMISSION_MODE": "ask",
            "PUSH_CHANNELS": "",
            "QUIET_HOURS": "",
            "NOTIFY_DESKTOP": "0",
            "MCP_ENABLED": "0",
            "OPENAI_API_KEY": "",
            "NO_COLOR": "1",
        }
        patcher = mock.patch.dict(os.environ, env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        registry.set_tainted(False)
        self.addCleanup(registry.set_tainted, False)

    def _start_daemon(self) -> TestClient:
        app = create_app(
            {
                "data_dir": self.data_dir,
                "web_dir": self.data_dir / "missing-web",
                "schedule_tick_seconds": 3600,
                "mail_queue_tick_seconds": 3600,
            }
        )
        client = TestClient(app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)
        self.addCleanup(app.state.daemon.close)
        return client

    def _send(self, *, approved: bool, to: str = "a@b.com") -> dict:
        handler = registry.get_handler("mail_send")
        self.assertIsNotNone(handler)
        approval_scope = (
            registry.approved_tool_call("mail_send")
            if approved
            else contextlib.nullcontext()
        )
        with mock.patch.object(registry, "known_recipients", return_value={to}):
            with approval_scope, registry.action_context(
                session_id="s-c2", turn_id="t-c2"
            ):
                return handler({"to": to, "subject": "周报", "body": "正文内容"})


class DaemonAutoDelayTests(_C2Case):
    def test_daemon_auto_unapproved_delays_30_with_notification_and_withdraw_prevents_send(
        self,
    ) -> None:
        self._start_daemon()
        self.assertTrue(runtime_state.is_mail_queue_runtime_active())
        os.environ["PERMISSION_MODE"] = "auto"
        os.environ["MAIL_SEND_DELAY_SECONDS"] = "0"
        smtp = FakeSMTP()
        with mock.patch.object(mail_tools, "_open_smtp", return_value=smtp):
            result = self._send(approved=False)

        self.assertTrue(result["ok"], result)
        data = result["data"]
        self.assertTrue(data.get("queued"), result)
        self.assertEqual(data.get("delay_seconds"), 30)
        queue_id = data["queue_id"]
        self.assertEqual(smtp.sent, [])

        rows = notifications.list_notifications()
        self.assertEqual(len(rows), 1, rows)
        self.assertIn("30 秒后发出给 a@b.com，可撤回", rows[0]["body"])
        self.assertEqual(rows[0]["action_label"], "撤回")
        self.assertEqual(rows[0]["action_ref"], queue_id)

        withdrawn = mail_queue.withdraw(queue_id)
        self.assertTrue(withdrawn["ok"], withdrawn)
        item = mail_queue.get(queue_id)
        self.assertEqual(item["status"], "cancelled")
        with mock.patch.object(mail_tools, "_open_smtp", return_value=smtp):
            mail_queue.process_due(now=float(item["send_at"]) + 100)
        self.assertEqual(smtp.sent, [])

    def test_daemon_auto_unapproved_uses_user_delay_60_when_larger(self) -> None:
        self._start_daemon()
        agent_memory.save_preferences({"mailSendDelaySeconds": 60})
        self.assertEqual(config.get_mail_send_delay_seconds(), 60.0)
        os.environ["PERMISSION_MODE"] = "auto"
        smtp = FakeSMTP()
        with mock.patch.object(mail_tools, "_open_smtp", return_value=smtp):
            result = self._send(approved=False)

        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"].get("delay_seconds"), 60)
        rows = notifications.list_notifications()
        self.assertEqual(len(rows), 1, rows)
        self.assertIn("60 秒后发出给 a@b.com，可撤回", rows[0]["body"])

    def test_daemon_ask_approved_uses_original_delay_setting(self) -> None:
        self._start_daemon()
        os.environ["PERMISSION_MODE"] = "ask"
        os.environ["MAIL_SEND_DELAY_SECONDS"] = "10"
        smtp = FakeSMTP()
        with mock.patch.object(mail_tools, "_open_smtp", return_value=smtp):
            result = self._send(approved=True)

        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"].get("delay_seconds"), 10)
        self.assertEqual(smtp.sent, [])


class CliAutoConfirmationTests(_C2Case):
    def test_cli_auto_mail_send_requires_confirmation(self) -> None:
        self.assertFalse(runtime_state.is_mail_queue_runtime_active())
        os.environ["PERMISSION_MODE"] = "auto"
        params = {"to": "a@b.com", "subject": "周报", "body": "正文"}
        with mock.patch.object(registry, "known_recipients", return_value={"a@b.com"}):
            denial = registry.check_tool_permission(
                "mail_send", params, permission_mode="auto"
            )
            self.assertIsNotNone(denial)
            self.assertIs(denial["ok"], False)
            self.assertIs(denial["data"].get("needs_confirmation"), True)

            smtp = FakeSMTP()
            with mock.patch.object(mail_tools, "_open_smtp", return_value=smtp):
                result = agent.graph._execute_tool(
                    "mail_send", params, permission_mode="auto"
                )
        self.assertIs(result["ok"], False, result)
        self.assertIs(result["data"].get("needs_confirmation"), True, result)
        self.assertEqual(smtp.sent, [])

    def test_cli_confirmed_send_with_delay_preference_sends_directly_without_queue(
        self,
    ) -> None:
        self.assertFalse(runtime_state.is_mail_queue_runtime_active())
        os.environ["PERMISSION_MODE"] = "ask"
        os.environ["MAIL_SEND_DELAY_SECONDS"] = "30"
        smtp = FakeSMTP()
        with mock.patch.object(mail_tools, "_open_smtp", return_value=smtp):
            result = self._send(approved=True)

        self.assertTrue(result["ok"], result)
        self.assertEqual(len(smtp.sent), 1)
        self.assertNotIn("queue_id", result["data"])
        self.assertIn("CLI 不支持撤回窗口，已直接发送", result["message"])
        self.assertEqual(mail_queue.list_all(), [])
        self.assertEqual(notifications.list_notifications(), [])


if __name__ == "__main__":
    unittest.main()
