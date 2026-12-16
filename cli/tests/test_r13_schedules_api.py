"""R13 定时任务页所需的后端契约测试：name、最近结果、通知关联 schedule_id。"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from daemon import notifications
from daemon.schedule import default_db_path
from daemon.server import create_app


class _R13Case(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="r13-schedules-")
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
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.daemon = self.app.state.daemon
        self.headers = {"X-PA-Token": self.daemon.token}


class ScheduleListContractTests(_R13Case):
    def test_list_returns_name_and_empty_last_result(self) -> None:
        created = self.daemon.schedules.create(
            "s1", "整理早报", "0 8 * * *", name="每日早报"
        )
        response = self.client.get("/api/schedules", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        item = response.json()["schedules"][0]
        self.assertEqual(item["id"], created["id"])
        self.assertEqual(item["name"], "每日早报")
        self.assertEqual(item["cron"], "0 8 * * *")
        self.assertIn("nextRunAt", item)
        self.assertIsNone(item["lastResult"])
        self.assertIsNone(item["lastResultAt"])

    def test_post_accepts_name(self) -> None:
        response = self.client.post(
            "/api/schedules",
            json={
                "sessionId": "s1",
                "prompt": "跑早报",
                "cron": "0 8 * * *",
                "name": "晨间汇总",
            },
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["schedule"]["name"], "晨间汇总")
        listed = self.client.get("/api/schedules", headers=self.headers).json()
        self.assertEqual(listed["schedules"][0]["name"], "晨间汇总")

    def test_last_result_uses_latest_notification_per_schedule(self) -> None:
        first = self.daemon.schedules.create(
            "s1", "任务一", "0 8 * * *", name="任务一"
        )
        second = self.daemon.schedules.create(
            "s2", "任务二", "0 9 * * *", name="任务二"
        )
        notifications.add_notification(
            "任务一", "旧结果", "schedule", "s1", schedule_id=first["id"]
        )
        time.sleep(0.01)
        newest = notifications.add_notification(
            "任务一", "新结果", "schedule", "s1", schedule_id=first["id"]
        )
        notifications.add_notification(
            "任务二", "另一个结果", "schedule", "s2", schedule_id=second["id"]
        )

        response = self.client.get("/api/schedules", headers=self.headers)
        rows = {item["id"]: item for item in response.json()["schedules"]}
        self.assertEqual(rows[first["id"]]["lastResult"], "新结果")
        self.assertAlmostEqual(
            rows[first["id"]]["lastResultAt"], newest["created_at"], places=3
        )
        self.assertEqual(rows[second["id"]]["lastResult"], "另一个结果")

        listed = self.client.get("/api/notifications", headers=self.headers).json()
        by_body = {item["body"]: item for item in listed["notifications"]}
        self.assertEqual(by_body["新结果"]["scheduleId"], first["id"])
        self.assertEqual(by_body["另一个结果"]["scheduleId"], second["id"])


class ScheduleTickResultTests(_R13Case):
    def setUp(self) -> None:
        super().setUp()
        self._agent_patcher = mock.patch(
            "daemon.runtime.run_agent", side_effect=self._fake_agent
        )
        self._agent_patcher.start()
        self.addCleanup(self._agent_patcher.stop)

    @staticmethod
    def _fake_agent(text, **kwargs):
        kwargs["callbacks"].fire_chunk("reply")
        return "早报生成完毕"

    def _wait_for(self, predicate, timeout: float = 5.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return
            time.sleep(0.02)
        self.fail("等待条件超时")

    def test_tick_result_shows_up_in_schedule_list(self) -> None:
        created = self.daemon.schedules.create(
            "s-tick", "跑一下早报", "* * * * *", name="每日早报"
        )
        fired = asyncio.run(self.daemon.tick_schedules(now=time.time() + 3600))
        self.assertEqual(fired, 1)
        self._wait_for(lambda: len(notifications.list_notifications()) == 1)

        listed = self.client.get("/api/schedules", headers=self.headers).json()
        item = next(row for row in listed["schedules"] if row["id"] == created["id"])
        self.assertEqual(item["name"], "每日早报")
        self.assertIn("早报生成完毕", item["lastResult"])
        self.assertIsInstance(item["lastResultAt"], float)
        self.assertGreater(item["lastResultAt"], 0)

        notices = self.client.get("/api/notifications", headers=self.headers).json()
        self.assertEqual(notices["notifications"][0]["scheduleId"], created["id"])


class NotificationMigrationTests(_R13Case):
    def test_old_notifications_table_gets_schedule_id_column(self) -> None:
        db_path = default_db_path()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(db_path))
        try:
            connection.execute("DROP TABLE IF EXISTS notifications")
            connection.execute(
                """
                CREATE TABLE notifications (
                    id TEXT PRIMARY KEY,
                    created_at REAL,
                    title TEXT,
                    body TEXT,
                    source TEXT,
                    session_id TEXT,
                    read INTEGER DEFAULT 0
                )
                """
            )
            connection.commit()
        finally:
            connection.close()

        row = notifications.add_notification(
            "旧库升级", "升级后结果", "schedule", "s-old", schedule_id="sched-old"
        )
        self.assertEqual(row["schedule_id"], "sched-old")
        latest = notifications.latest_schedule_results()
        self.assertEqual(latest["sched-old"]["body"], "升级后结果")


if __name__ == "__main__":
    unittest.main()
