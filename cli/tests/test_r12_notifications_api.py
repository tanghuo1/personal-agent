"""R12 通知中心接口与定时任务结果入通知测试。"""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from daemon import notifications
from daemon.server import create_app


class _R12Case(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="r12-notifications-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        env = {
            "DATA_DIR": self.temp.name,
            "PUSH_CHANNELS": "",
            "QUIET_HOURS": "",
            "BARK_KEY": "",
            "NTFY_TOPIC": "",
            "FEISHU_WEBHOOK_URL": "",
            "MAIL_ACCOUNTS": "",
            "NOTIFY_DESKTOP": "0",
            "OUTBOUND_PROXY": "",
        }
        patcher = mock.patch.dict(os.environ, env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.app = create_app(
            {
                "data_dir": self.root,
                "web_dir": self.root / "missing-web",
                "schedule_tick_seconds": 3600,
            }
        )
        self.daemon = self.app.state.daemon
        self.headers = {"X-PA-Token": self.daemon.token}


class NotificationApiTests(_R12Case):
    def setUp(self) -> None:
        super().setUp()
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def _seed(self, count: int = 3) -> list[dict]:
        rows = []
        for index in range(count):
            rows.append(
                notifications.add_notification(
                    f"标题{index}",
                    f"正文{index}",
                    "test",
                    f"s{index}",
                )
            )
        return rows

    def test_list_and_unread_count(self) -> None:
        self._seed(3)
        first = notifications.list_notifications()[0]
        notifications.mark_read(first["id"])

        response = self.client.get("/api/notifications", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(len(payload["notifications"]), 3)
        self.assertEqual(payload["unreadCount"], 2)
        self.assertEqual(
            payload["notifications"][0]["id"], first["id"]
        )
        self.assertIs(payload["notifications"][0]["read"], True)

    def test_unread_filter_and_limit(self) -> None:
        rows = self._seed(4)
        notifications.mark_read(rows[0]["id"])

        response = self.client.get(
            "/api/notifications?unread=1&limit=2", headers=self.headers
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(len(payload["notifications"]), 2)
        self.assertEqual(payload["unreadCount"], 3)
        self.assertTrue(all(not item["read"] for item in payload["notifications"]))

        response = self.client.get(
            "/api/notifications?unread=true&limit=10", headers=self.headers
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["notifications"]), 3)

        response = self.client.get(
            "/api/notifications?limit=abc", headers=self.headers
        )
        self.assertEqual(response.status_code, 400)

    def test_mark_read_and_missing_id(self) -> None:
        rows = self._seed(2)
        response = self.client.post(
            f"/api/notifications/{rows[0]['id']}/read", headers=self.headers
        )
        self.assertEqual(response.status_code, 200)
        self.assertIs(response.json()["ok"], True)
        self.assertEqual(notifications.unread_count(), 1)
        self.assertTrue(
            next(
                item
                for item in notifications.list_notifications()
                if item["id"] == rows[0]["id"]
            )["read"]
        )

        missing = self.client.post(
            "/api/notifications/missing-id/read", headers=self.headers
        )
        self.assertEqual(missing.status_code, 404)

    def test_mark_all_read(self) -> None:
        self._seed(3)
        response = self.client.post(
            "/api/notifications/read-all", headers=self.headers
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["updated"], 3)
        self.assertEqual(notifications.unread_count(), 0)
        listed = self.client.get("/api/notifications", headers=self.headers).json()
        self.assertEqual(listed["unreadCount"], 0)
        self.assertTrue(all(item["read"] for item in listed["notifications"]))

    def test_requires_token(self) -> None:
        self.assertEqual(self.client.get("/api/notifications").status_code, 401)
        self.assertEqual(
            self.client.post("/api/notifications/n1/read").status_code, 401
        )
        self.assertEqual(
            self.client.post("/api/notifications/read-all").status_code, 401
        )


class ScheduleNotificationTests(_R12Case):
    def setUp(self) -> None:
        super().setUp()
        self._agent_patcher = mock.patch(
            "daemon.runtime.run_agent", side_effect=self._fake_agent
        )
        self._agent_patcher.start()
        self.addCleanup(self._agent_patcher.stop)
        # 本类不经过 TestClient lifespan：显式关闭 daemon，等在跑的回合线程
        # 和通知线程都结束并释放 events.db，再让 temp.cleanup 删临时目录。
        self.addCleanup(self.daemon.close)

    @staticmethod
    def _fake_agent(text, **kwargs):
        kwargs["callbacks"].fire_chunk("reply")
        return getattr(ScheduleNotificationTests, "_reply_text", "定时结果已完成")

    def _wait_for(self, predicate, timeout: float = 5.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return
            time.sleep(0.02)
        self.fail("等待条件超时")

    def test_schedule_turn_end_adds_notification(self) -> None:
        ScheduleNotificationTests._reply_text = "定时结果已完成"
        self.daemon.schedules.create(
            "s-sched",
            "跑一下早报",
            "* * * * *",
            name="每日早报",
        )
        fired = self.client_tick(now=time.time() + 3600)
        self.assertEqual(fired, 1)
        self._wait_for(lambda: len(notifications.list_notifications()) == 1)
        rows = notifications.list_notifications()
        row = rows[0]
        self.assertEqual(row["source"], "schedule")
        self.assertEqual(row["title"], "每日早报")
        self.assertEqual(row["session_id"], "s-sched")
        self.assertIn("定时结果已完成", row["body"])

    def test_schedule_body_truncated_to_200_chars(self) -> None:
        ScheduleNotificationTests._reply_text = "甲" * 500
        self.daemon.schedules.create(
            "s-long", "长结果", "* * * * *", name="长任务"
        )
        self.assertEqual(self.client_tick(now=time.time() + 3600), 1)
        self._wait_for(lambda: len(notifications.list_notifications()) == 1)
        row = notifications.list_notifications()[0]
        self.assertEqual(len(row["body"]), 200)
        self.assertEqual(row["body"], "甲" * 200)

    def test_notification_failure_only_logs(self) -> None:
        ScheduleNotificationTests._reply_text = "仍然完成"
        self.daemon.schedules.create(
            "s-fail", "会失败", "* * * * *", name="失败通知"
        )
        with mock.patch.object(
            notifications, "add_notification", side_effect=RuntimeError("db down")
        ):
            self.assertEqual(self.client_tick(now=time.time() + 3600), 1)
            self._wait_for(lambda: not self.daemon.runtime.is_streaming("s-fail"))
            time.sleep(0.1)
        self.assertEqual(notifications.list_notifications(), [])

    def client_tick(self, now: float) -> int:
        import asyncio

        return asyncio.run(self.daemon.tick_schedules(now=now))


if __name__ == "__main__":
    unittest.main()
