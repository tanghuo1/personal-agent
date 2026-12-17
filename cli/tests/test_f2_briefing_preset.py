"""F2：每日早报一键开启（设置页开关 + 预设定时任务 + 无事不弹系统通知）。

先红后绿：本文件在改动前运行，接口 /api/briefing-preset、schedules.source、
notifications.silent 都还不存在，新增用例必须失败。
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from daemon import notifications
from daemon.schedule import ScheduleStore, default_db_path
from daemon.server import create_app


class _F2Case(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="f2-briefing-")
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
            "MCP_ENABLED": "0",
            "OPENAI_API_KEY": "",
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

    def _get_preset(self) -> dict:
        response = self.client.get("/api/briefing-preset", headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _put_preset(self, body: dict):
        return self.client.put(
            "/api/briefing-preset", json=body, headers=self.headers
        )


class BriefingPresetApiTests(_F2Case):
    def test_defaults_disabled_time_0800_and_no_schedule(self) -> None:
        payload = self._get_preset()
        self.assertIs(payload["enabled"], False)
        self.assertEqual(payload["time"], "08:00")
        self.assertIsNone(payload.get("schedule"))
        listed = self.client.get("/api/schedules", headers=self.headers).json()
        self.assertEqual(listed["schedules"], [])

    def test_enable_creates_preset_schedule_and_repeat_is_idempotent(self) -> None:
        first = self._put_preset({"enabled": True, "time": "08:00"})
        self.assertEqual(first.status_code, 200, first.text)
        payload = first.json()
        self.assertIs(payload["enabled"], True)
        self.assertEqual(payload["time"], "08:00")
        schedule = payload["schedule"]
        self.assertEqual(schedule["source"], "preset:briefing")
        self.assertEqual(schedule["createdBy"], "user")
        self.assertEqual(schedule["cron"], "0 8 * * *")
        self.assertEqual(schedule["name"], "每日早报")
        self.assertIn("daily_briefing", schedule["prompt"])
        self.assertIn("今日无事", schedule["prompt"])
        self.assertIn("有事才说", schedule["prompt"])

        # 重复开启：不重复创建，同一条任务原样返回。
        second = self._put_preset({"enabled": True, "time": "08:00"})
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()["schedule"]["id"], schedule["id"])
        listed = self.client.get("/api/schedules", headers=self.headers).json()
        presets = [
            item
            for item in listed["schedules"]
            if item.get("source") == "preset:briefing"
        ]
        self.assertEqual(len(presets), 1)
        self.assertEqual(len(listed["schedules"]), 1)

    def test_change_time_updates_same_schedule(self) -> None:
        created = self._put_preset({"enabled": True, "time": "08:00"}).json()
        changed = self._put_preset({"enabled": True, "time": "09:30"})
        self.assertEqual(changed.status_code, 200, changed.text)
        payload = changed.json()
        self.assertEqual(payload["time"], "09:30")
        self.assertEqual(payload["schedule"]["id"], created["schedule"]["id"])
        self.assertEqual(payload["schedule"]["cron"], "30 9 * * *")
        listed = self.client.get("/api/schedules", headers=self.headers).json()
        self.assertEqual(len(listed["schedules"]), 1)

    def test_disable_deletes_preset_schedule_and_keeps_time(self) -> None:
        created = self._put_preset({"enabled": True, "time": "07:45"}).json()
        self.assertEqual(created["enabled"], True)

        disabled = self._put_preset({"enabled": False, "time": "07:45"})
        self.assertEqual(disabled.status_code, 200, disabled.text)
        payload = disabled.json()
        self.assertIs(payload["enabled"], False)
        self.assertEqual(payload["time"], "07:45")
        self.assertIsNone(payload["schedule"])
        listed = self.client.get("/api/schedules", headers=self.headers).json()
        self.assertEqual(listed["schedules"], [])

        state = self._get_preset()
        self.assertIs(state["enabled"], False)
        self.assertEqual(state["time"], "07:45")

        # 关闭后再开：重新创建一条，不残留旧任务。
        reenabled = self._put_preset({"enabled": True, "time": "07:45"})
        self.assertEqual(reenabled.status_code, 200, reenabled.text)
        listed = self.client.get("/api/schedules", headers=self.headers).json()
        self.assertEqual(len(listed["schedules"]), 1)
        self.assertEqual(listed["schedules"][0]["source"], "preset:briefing")

    def test_invalid_time_or_enabled_returns_400(self) -> None:
        bad_time = self._put_preset({"enabled": True, "time": "25:00"})
        self.assertEqual(bad_time.status_code, 400)
        self.assertIn("time", bad_time.json()["error"])

        bad_enabled = self._put_preset({"enabled": "yes", "time": "08:00"})
        self.assertEqual(bad_enabled.status_code, 400)
        self.assertIn("enabled", bad_enabled.json()["error"])

        listed = self.client.get("/api/schedules", headers=self.headers).json()
        self.assertEqual(listed["schedules"], [])

    def test_requires_token(self) -> None:
        self.assertEqual(self.client.get("/api/briefing-preset").status_code, 401)
        self.assertEqual(
            self.client.put(
                "/api/briefing-preset", json={"enabled": True, "time": "08:00"}
            ).status_code,
            401,
        )


class BriefingPresetMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="f2-migration-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        env = mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.root / "data"),
                "PUSH_CHANNELS": "",
                "NOTIFY_DESKTOP": "0",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

    def test_old_schedules_table_migration_adds_source_with_backup(self) -> None:
        data_dir = self.root / "old-data"
        db_path = data_dir / "daemon" / "events.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(db_path))
        try:
            connection.executescript(
                """
                CREATE TABLE schedules (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    cron TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL,
                    last_run_at REAL,
                    next_run_at REAL,
                    name TEXT NOT NULL DEFAULT '',
                    created_by TEXT NOT NULL DEFAULT 'user'
                );
                CREATE INDEX schedules_due_idx
                    ON schedules(enabled, next_run_at);
                INSERT INTO schedules(
                    id, session_id, prompt, cron, enabled, created_at,
                    last_run_at, next_run_at, name, created_by
                ) VALUES (
                    'old1', 's1', '旧任务', '0 8 * * *', 1, 1000,
                    NULL, 2000, '旧名', 'agent'
                );
                """
            )
            connection.commit()
        finally:
            connection.close()

        store = ScheduleStore(db_path)
        check_conn = sqlite3.connect(str(db_path))
        try:
            columns = {
                str(row[1])
                for row in check_conn.execute(
                    "PRAGMA table_info(schedules)"
                ).fetchall()
            }
        finally:
            check_conn.close()
        self.assertIn("source", columns)
        old = store.get("old1")
        self.assertIsNotNone(old)
        self.assertEqual(old["source"], "")
        self.assertEqual(old["created_by"], "agent")

        backup_dir = data_dir / "backups"
        backups = sorted(backup_dir.glob("*.zip"))
        self.assertEqual(len(backups), 1, backups)
        with zipfile.ZipFile(backups[0]) as archive:
            self.assertIn("daemon/events.db", archive.namelist())
            raw = archive.read("daemon/events.db")
        snapshot = self.root / "snapshot.db"
        snapshot.write_bytes(raw)
        snap_conn = sqlite3.connect(str(snapshot))
        try:
            snap_columns = {
                str(row[1])
                for row in snap_conn.execute(
                    "PRAGMA table_info(schedules)"
                ).fetchall()
            }
            self.assertNotIn("source", snap_columns, "备份应发生在 ALTER 之前")
        finally:
            snap_conn.close()

        # 幂等：再次打开不报错、不重复建备份、存量数据仍在。
        store_again = ScheduleStore(db_path)
        self.assertEqual(store_again.get("old1")["source"], "")
        self.assertEqual(sorted(backup_dir.glob("*.zip")), backups)

        created = store_again.create(
            "s2",
            "预置任务",
            "0 8 * * *",
            created_by="user",
            source="preset:briefing",
        )
        self.assertEqual(created["source"], "preset:briefing")
        self.assertEqual(store_again.list_by_source("preset:briefing"), [created])

    def test_old_notifications_table_migration_adds_silent_column(self) -> None:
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
            "每日早报", "今日无事", "schedule", "daily-briefing", silent=True
        )
        self.assertIs(row["silent"], True)
        listed = notifications.list_notifications()
        self.assertIs(listed[0]["silent"], True)

        # 再次触发 schema 检查（模拟重启）不报错。
        notifications._INITIALIZED.discard(str(db_path.resolve()))
        again = notifications.add_notification("普通通知", "正文", "test")
        self.assertIs(again["silent"], False)


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.reply = "今天有 2 件待办"

    def __call__(self, text: str, **kwargs):
        context = kwargs.get("context")
        self.calls.append(
            {
                "text": text,
                "permission": getattr(context, "permission_mode", None),
            }
        )
        callbacks = kwargs.get("callbacks")
        if callbacks is not None:
            callbacks.fire_chunk(self.reply)
        return self.reply


class BriefingPresetRunTests(_F2Case):
    def setUp(self) -> None:
        super().setUp()
        self.recorder = _Recorder()
        agent_patch = mock.patch(
            "daemon.runtime.run_agent", side_effect=self.recorder
        )
        agent_patch.start()
        self.addCleanup(agent_patch.stop)

    def _wait_for(self, predicate, timeout: float = 5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.02)
        self.fail("等待条件超时")

    def _enable_and_get_schedule(self) -> dict:
        response = self._put_preset({"enabled": True, "time": "08:00"})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["schedule"]

    def test_quiet_briefing_records_silent_notification_and_inherits_user_mode(
        self,
    ) -> None:
        schedule = self._enable_and_get_schedule()
        # 用户创建（非助手创建）：auto 模式下沿用会话权限，不被强制降为 ask。
        self.daemon.store.upsert_session(
            schedule["sessionId"], model="m1", permission_mode="auto"
        )
        self.recorder.reply = "今日无事"
        with mock.patch.object(notifications, "dispatch_push") as push:
            fired = asyncio.run(
                self.daemon.tick_schedules(now=time.time() + 2 * 86400)
            )
            self.assertEqual(fired, 1)
            rows = self._wait_for(
                lambda: notifications.list_notifications()
            )
            push.assert_not_called()

        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["source"], "schedule")
        self.assertEqual(row["schedule_id"], schedule["id"])
        self.assertIs(row["silent"], True)
        self.assertIn("今日无事", row["body"])
        self.assertEqual(self.recorder.calls[-1]["permission"], "auto")

        listed = self.client.get("/api/notifications", headers=self.headers).json()
        self.assertIs(listed["notifications"][0]["silent"], True)

    def test_non_quiet_briefing_notification_is_not_silent(self) -> None:
        schedule = self._enable_and_get_schedule()
        self.recorder.reply = "今天有 2 件待办：交周报"
        fired = asyncio.run(self.daemon.tick_schedules(now=time.time() + 2 * 86400))
        self.assertEqual(fired, 1)
        rows = self._wait_for(lambda: notifications.list_notifications())
        row = rows[0]
        self.assertEqual(row["schedule_id"], schedule["id"])
        self.assertIs(row["silent"], False)
        self.assertIn("交周报", row["body"])
        listed = self.client.get("/api/notifications", headers=self.headers).json()
        self.assertIs(listed["notifications"][0]["silent"], False)


if __name__ == "__main__":
    unittest.main()
