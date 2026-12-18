"""B3：发送中重启不重发；发信撤回窗口偏好覆盖环境变量。"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

import agent.graph  # noqa: F401,E402  按生产入口顺序先导入 graph
from agent import config, memory as agent_memory  # noqa: E402
from daemon import actions as actions_store  # noqa: E402
from daemon import mail_queue, notifications  # noqa: E402
from daemon.schedule import default_db_path  # noqa: E402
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
    def __init__(self):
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


class _B3Case(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="b3-mail-restart-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.data_dir = self.root / "data"
        env = {
            "DATA_DIR": str(self.data_dir),
            "MAIL_ACCOUNTS": json.dumps([ACCOUNT], ensure_ascii=False),
            "MAIL_SEND_DELAY_SECONDS": "",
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

    def _make_app(self):
        return create_app(
            {
                "data_dir": self.data_dir,
                "web_dir": self.data_dir / "missing-web",
                "schedule_tick_seconds": 3600,
                "mail_queue_tick_seconds": 3600,
            }
        )

    def _enqueue(self, delay: int = 30, to: str = "a@b.com"):
        os.environ["MAIL_SEND_DELAY_SECONDS"] = str(delay)
        handler = registry.get_handler("mail_send")
        self.assertIsNotNone(handler)
        with mock.patch.object(registry, "known_recipients", return_value={to}):
            with registry.action_context(session_id="s-b3", turn_id="t-b3"):
                return handler({"to": to, "subject": "周报", "body": "正文"})


class SendingRestartTests(_B3Case):
    def test_sending_on_restart_becomes_failed_without_resend(self) -> None:
        smtp = FakeSMTP()
        with mock.patch.object(mail_tools, "_open_smtp", return_value=smtp):
            result = self._enqueue(delay=30)
        self.assertTrue(result["ok"], result)
        queue_id = result["data"]["queue_id"]
        item = mail_queue.get(queue_id)
        self.assertIsNotNone(item)

        # 模拟上次进程在 SMTP 发送中途退出：队列停在 sending。
        db = sqlite3.connect(str(default_db_path()))
        try:
            with db:
                db.execute(
                    "UPDATE mail_queue SET status = 'sending' WHERE id = ?",
                    (queue_id,),
                )
        finally:
            db.close()
        self.assertEqual(mail_queue.get(queue_id)["status"], "sending")

        restart_now = float(item["send_at"]) + 120
        with mock.patch.object(mail_queue.time, "time", return_value=restart_now):
            app2 = self._make_app()
        self.addCleanup(lambda: app2.state.daemon.close())

        # 重启后不再发送，即使已经过点。
        with mock.patch.object(mail_tools, "_open_smtp", return_value=smtp):
            sent = mail_queue.process_due(now=restart_now + 200)
        self.assertEqual(sent, [])
        self.assertEqual(smtp.sent, [])

        recovered = mail_queue.get(queue_id)
        self.assertEqual(recovered["status"], "failed")

        notes = notifications.list_notifications()
        unknown_notes = [
            row
            for row in notes
            if "结果未知" in row["body"] and "已发送" in row["body"]
        ]
        self.assertTrue(unknown_notes, notes)
        self.assertIn("a@b.com", unknown_notes[0]["body"])

        rows = actions_store.list_actions()
        mail_rows = [row for row in rows if row["tool"] == "mail_send"]
        self.assertTrue(mail_rows, rows)
        self.assertEqual(mail_rows[0]["result"], "unknown")


class PreferenceDelayTests(_B3Case):
    def test_preference_overrides_environment_variable(self) -> None:
        os.environ["MAIL_SEND_DELAY_SECONDS"] = "10"
        self.assertEqual(config.get_mail_send_delay_seconds(), 10.0)

        agent_memory.save_preferences({"mailSendDelaySeconds": 30})
        self.assertEqual(config.get_mail_send_delay_seconds(), 30.0)
        self.assertEqual(config.get_settings().mail_send_delay_seconds, 30.0)

        # 偏好显式设为 0 时也优先于环境变量。
        agent_memory.save_preferences({"mailSendDelaySeconds": 0})
        self.assertEqual(config.get_mail_send_delay_seconds(), 0.0)

        # 清掉偏好后回退到环境变量。
        agent_memory.save_preferences({})
        self.assertEqual(config.get_mail_send_delay_seconds(), 10.0)

        os.environ["MAIL_SEND_DELAY_SECONDS"] = "abc"
        self.assertEqual(config.get_mail_send_delay_seconds(), 0.0)

    def test_preferences_api_saves_mail_send_delay_seconds(self) -> None:
        app = self._make_app()
        daemon = app.state.daemon
        headers = {"X-PA-Token": daemon.token}
        client = TestClient(app)
        client.__enter__()
        self.addCleanup(client.__exit__, None, None, None)

        response = client.patch(
            "/api/preferences",
            headers=headers,
            json={"mailSendDelaySeconds": 45},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json()["preferences"].get("mailSendDelaySeconds"), 45
        )
        self.assertEqual(agent_memory.load_preferences().get("mailSendDelaySeconds"), 45)

        bad_negative = client.patch(
            "/api/preferences",
            headers=headers,
            json={"mailSendDelaySeconds": -1},
        )
        self.assertEqual(bad_negative.status_code, 400, bad_negative.text)

        bad_type = client.patch(
            "/api/preferences",
            headers=headers,
            json={"mailSendDelaySeconds": "abc"},
        )
        self.assertEqual(bad_type.status_code, 400, bad_type.text)


if __name__ == "__main__":
    unittest.main()
