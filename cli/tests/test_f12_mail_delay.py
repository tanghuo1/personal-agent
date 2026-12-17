"""F12：发信撤回窗口（MAIL_SEND_DELAY_SECONDS 延迟发送队列 + 撤回）。

先红后绿：本文件在改动前运行会因配置项/发送队列缺失而失败。
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import time
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

import agent.graph  # noqa: F401,E402  按生产入口顺序先导入 graph
from agent import config  # noqa: E402
from daemon import notifications  # noqa: E402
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
        self.login_calls: list[tuple[str, str]] = []
        self.quit_called = False

    def login(self, user, credential):
        self.login_calls.append((user, credential))
        return ("235", b"authenticated")

    def send_message(self, message):
        self.sent.append(message)
        return {}

    def quit(self):
        self.quit_called = True
        return ("221", [b"bye"])

    def close(self):
        pass


class _F12Case(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="f12-mail-delay-")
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
        app = create_app(
            {
                "data_dir": self.data_dir,
                "web_dir": self.data_dir / "missing-web",
                "schedule_tick_seconds": 3600,
                "mail_queue_tick_seconds": 3600,
            }
        )
        return app

    def _enqueue_via_registry(
        self,
        delay: int = 30,
        to: str = "a@b.com",
        subject: str = "周报",
        body: str = "正文内容",
    ):
        os.environ["MAIL_SEND_DELAY_SECONDS"] = str(delay)
        handler = registry.get_handler("mail_send")
        self.assertIsNotNone(handler)
        with mock.patch.object(registry, "known_recipients", return_value={to}):
            with registry.action_context(session_id="s-mail", turn_id="t-mail"):
                return handler({"to": to, "subject": subject, "body": body})


class ConfigDelayTests(_F12Case):
    def test_config_default_zero_and_env_override(self) -> None:
        os.environ.pop("MAIL_SEND_DELAY_SECONDS", None)
        self.assertEqual(config.get_mail_send_delay_seconds(), 0.0)
        self.assertEqual(config.get_settings().mail_send_delay_seconds, 0.0)

        os.environ["MAIL_SEND_DELAY_SECONDS"] = "30"
        self.assertEqual(config.get_mail_send_delay_seconds(), 30.0)
        self.assertEqual(config.get_settings().mail_send_delay_seconds, 30.0)

        os.environ["MAIL_SEND_DELAY_SECONDS"] = "abc"
        self.assertEqual(config.get_mail_send_delay_seconds(), 0.0)

        os.environ["MAIL_SEND_DELAY_SECONDS"] = "-5"
        self.assertEqual(config.get_mail_send_delay_seconds(), 0.0)


class DelayZeroTests(_F12Case):
    def test_delay_zero_sends_immediately_unchanged(self) -> None:
        from daemon import mail_queue

        os.environ["MAIL_SEND_DELAY_SECONDS"] = "0"
        smtp = FakeSMTP()
        with mock.patch.object(mail_tools, "_open_smtp", return_value=smtp):
            result = mail_tools.mail_send({"to": "a@b.com", "subject": "s", "body": "b"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(smtp.sent), 1)
        self.assertNotIn("queue_id", result["data"])
        self.assertEqual(mail_queue.list_all(), [])
        self.assertEqual(notifications.list_notifications(), [])


class DelayQueueTests(_F12Case):
    def test_delay_enqueues_notification_and_does_not_send(self) -> None:
        from daemon import mail_queue

        smtp = FakeSMTP()
        with mock.patch.object(mail_tools, "_open_smtp", return_value=smtp):
            result = self._enqueue_via_registry(delay=30)

        self.assertTrue(result["ok"], result)
        self.assertEqual(smtp.sent, [])
        data = result["data"]
        self.assertTrue(data.get("queue_id"))
        self.assertEqual(data.get("to"), ["a@b.com"])
        self.assertEqual(data.get("delay_seconds"), 30)
        self.assertGreater(float(data["send_at"]), time.time())

        items = mail_queue.list_all()
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["status"], "pending")
        self.assertEqual(item["recipients"], ["a@b.com"])
        self.assertEqual(item["session_id"], "s-mail")

        rows = notifications.list_notifications()
        self.assertEqual(len(rows), 1)
        self.assertIn("30 秒后发出给 a@b.com，可撤回", rows[0]["body"])
        self.assertEqual(rows[0]["action_label"], "撤回")
        self.assertEqual(rows[0]["action_ref"], item["id"])

    def test_withdraw_within_delay_prevents_smtp_and_records_cancelled(self) -> None:
        from daemon import actions as actions_store
        from daemon import mail_queue

        smtp = FakeSMTP()
        with mock.patch.object(mail_tools, "_open_smtp", return_value=smtp):
            result = self._enqueue_via_registry(delay=30)
        queue_id = result["data"]["queue_id"]
        item = mail_queue.get(queue_id)
        self.assertIsNotNone(item)

        withdrawn = mail_queue.withdraw(queue_id)
        self.assertTrue(withdrawn["ok"], withdrawn)
        self.assertEqual(mail_queue.get(queue_id)["status"], "cancelled")

        # 已过点也不再发出
        with mock.patch.object(mail_tools, "_open_smtp", return_value=smtp):
            mail_queue.process_due(now=float(item["send_at"]) + 100)
        self.assertEqual(smtp.sent, [])

        rows = actions_store.list_actions()
        cancelled = [row for row in rows if row["result"] == "cancelled"]
        self.assertEqual(len(cancelled), 1, rows)
        self.assertEqual(cancelled[0]["tool"], "mail_send")

        notes = notifications.list_notifications()
        self.assertEqual(notes[0]["action_label"], "")

    def test_due_time_sends_via_fake_smtp(self) -> None:
        from daemon import actions as actions_store
        from daemon import mail_queue

        smtp = FakeSMTP()
        with mock.patch.object(mail_tools, "_open_smtp", return_value=smtp):
            result = self._enqueue_via_registry(
                delay=30, subject="中文主题", body="延迟后的正文"
            )
        queue_id = result["data"]["queue_id"]
        item = mail_queue.get(queue_id)

        with mock.patch.object(mail_tools, "_open_smtp", return_value=smtp):
            before = mail_queue.process_due(now=float(item["send_at"]) - 5)
            self.assertEqual(before, [])
            self.assertEqual(smtp.sent, [])

            sent = mail_queue.process_due(now=float(item["send_at"]) + 1)
        self.assertEqual(len(sent), 1, sent)
        self.assertEqual(len(smtp.sent), 1)
        message = smtp.sent[0]
        self.assertEqual(message["To"], "a@b.com")
        self.assertEqual(message["Subject"], "中文主题")
        self.assertIn("延迟后的正文", message.get_content())
        self.assertEqual(mail_queue.get(queue_id)["status"], "sent")

        latest = actions_store.list_actions()[0]
        self.assertEqual(latest["result"], "ok")


class DelayRestartTests(_F12Case):
    def test_restart_pending_waits_and_overdue_sends_with_notification(self) -> None:
        from daemon import mail_queue

        smtp = FakeSMTP()
        with mock.patch.object(mail_tools, "_open_smtp", return_value=smtp):
            first = self._enqueue_via_registry(delay=30, to="a@b.com")
            second = self._enqueue_via_registry(delay=30, to="c@d.com")
        first_item = mail_queue.get(first["data"]["queue_id"])
        second_item = mail_queue.get(second["data"]["queue_id"])
        # 让第二封的预定时间早于重启时刻（模拟离线期间已过点）
        db = sqlite3.connect(str(default_db_path()))
        try:
            with db:
                db.execute(
                    "UPDATE mail_queue SET send_at = ? WHERE id = ?",
                    (time.time() - 120, second_item["id"]),
                )
        finally:
            db.close()
        second_item = mail_queue.get(second_item["id"])

        restart_now = float(second_item["send_at"]) + 60
        self.assertLess(restart_now, float(first_item["send_at"]))

        with mock.patch.object(mail_queue.time, "time", return_value=restart_now):
            app2 = self._make_app()  # 新 daemon 实例模拟重启恢复
        self.addCleanup(lambda: app2.state.daemon.close())

        with mock.patch.object(mail_tools, "_open_smtp", return_value=smtp):
            results = mail_queue.process_due(now=restart_now)
        self.assertEqual(len(results), 1, results)
        self.assertEqual(len(smtp.sent), 1)
        self.assertEqual(smtp.sent[0]["To"], "c@d.com")
        self.assertEqual(mail_queue.get(second_item["id"])["status"], "sent")
        self.assertEqual(mail_queue.get(first_item["id"])["status"], "pending")

        notes = notifications.list_notifications()
        recovered = [row for row in notes if "重启" in row["body"] or "重启" in row["title"]]
        self.assertTrue(recovered, notes)
        self.assertIn("c@d.com", recovered[0]["body"])

        # 未到点的那封到点后正常发出
        with mock.patch.object(mail_tools, "_open_smtp", return_value=smtp):
            results = mail_queue.process_due(now=float(first_item["send_at"]) + 1)
        self.assertEqual(len(results), 1, results)
        self.assertEqual(len(smtp.sent), 2)
        self.assertEqual(smtp.sent[1]["To"], "a@b.com")


class WithdrawApiTests(_F12Case):
    def setUp(self) -> None:
        super().setUp()
        self.app = self._make_app()
        self.daemon = self.app.state.daemon
        self.headers = {"X-PA-Token": self.daemon.token}
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def test_withdraw_endpoint_cancels_and_updates_actions(self) -> None:
        smtp = FakeSMTP()
        with mock.patch.object(mail_tools, "_open_smtp", return_value=smtp):
            result = self._enqueue_via_registry(delay=30)
        queue_id = result["data"]["queue_id"]

        actions = self.client.get("/api/actions", headers=self.headers).json()["actions"]
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["queueId"], queue_id)
        self.assertEqual(actions[0]["result"], "pending")

        denied = self.client.post(f"/api/mail/queue/{queue_id}/withdraw")
        self.assertEqual(denied.status_code, 401)

        response = self.client.post(
            f"/api/mail/queue/{queue_id}/withdraw", headers=self.headers
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["ok"])

        actions = self.client.get("/api/actions", headers=self.headers).json()["actions"]
        self.assertEqual(actions[0]["result"], "cancelled")
        self.assertIsNone(actions[0].get("queueId"))

        notes = self.client.get("/api/notifications", headers=self.headers).json()
        self.assertEqual(notes["notifications"][0]["actionLabel"], "")

        missing = self.client.post(
            "/api/mail/queue/no-such-id/withdraw", headers=self.headers
        )
        self.assertEqual(missing.status_code, 404)

        again = self.client.post(
            f"/api/mail/queue/{queue_id}/withdraw", headers=self.headers
        )
        self.assertEqual(again.status_code, 409)


if __name__ == "__main__":
    unittest.main()
