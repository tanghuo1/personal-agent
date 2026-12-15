"""定时任务工具测试（H2）：schedule_create / schedule_list / schedule_delete。

全部用例只读写临时 ``DATA_DIR``，不经过 HTTP，也不访问网络。
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from daemon.schedule import ScheduleStore, default_db_path
from tools import schedule_tools
from tools.registry import TOOL_REGISTRY


class ScheduleToolsCase(unittest.TestCase):
    """为每个用例准备独立的临时数据目录。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agent-schedule-tools-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        env = patch.dict(os.environ, {"DATA_DIR": self._tmp.name}, clear=False)
        env.start()
        self.addCleanup(env.stop)

    @property
    def db_path(self) -> Path:
        return self.root / "daemon" / "events.db"

    def store(self) -> ScheduleStore:
        return ScheduleStore(self.db_path)


class ScheduleCreateTests(ScheduleToolsCase):
    def test_create_valid_cron_returns_id_and_next_run(self) -> None:
        result = schedule_tools.schedule_create(
            {"cron": "*/30 * * * *", "prompt": "每 30 分钟汇报一次", "name": "半小时报"}
        )
        self.assertTrue(result["ok"], result)
        data = result["data"]
        self.assertTrue(data["id"])
        self.assertEqual(data["cron"], "*/30 * * * *")
        self.assertIsInstance(data["next_run_at"], float)
        self.assertGreater(data["next_run_at"], time.time() - 1)

        # 落库与 daemon 共用同一个 db 文件，store 里能查到。
        self.assertTrue(default_db_path().exists())
        self.assertEqual(default_db_path().resolve(), self.db_path.resolve())
        row = self.store().get(data["id"])
        self.assertIsNotNone(row)
        self.assertEqual(row["cron"], "*/30 * * * *")
        self.assertEqual(row["prompt"], "每 30 分钟汇报一次")
        self.assertEqual(row["name"], "半小时报")
        self.assertEqual(row["session_id"], "default")
        self.assertTrue(row["enabled"])

    def test_create_accepts_positional_args(self) -> None:
        result = schedule_tools.schedule_create("0 8 * * *", "每天 8 点早安", name="晨报")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["data"]["name"], "晨报")

    def test_create_invalid_cron_returns_readable_error_with_segment(self) -> None:
        result = schedule_tools.schedule_create(
            {"cron": "61 * * * *", "prompt": "非法分钟"}
        )
        self.assertFalse(result["ok"])
        self.assertIn("分钟", result["message"])
        self.assertEqual(self.store().list(), [])

    def test_create_invalid_field_count_returns_error(self) -> None:
        result = schedule_tools.schedule_create({"cron": "* * * *", "prompt": "少一段"})
        self.assertFalse(result["ok"])
        self.assertIn("5 段", result["message"])

    def test_create_missing_prompt_or_cron_fails(self) -> None:
        self.assertFalse(schedule_tools.schedule_create({"cron": "* * * * *", "prompt": " "})["ok"])
        self.assertFalse(schedule_tools.schedule_create({"cron": "", "prompt": "x"})["ok"])


class ScheduleListDeleteTests(ScheduleToolsCase):
    def test_list_returns_created_schedule(self) -> None:
        created = schedule_tools.schedule_create(
            {"cron": "0 9 * * 1", "prompt": "每周一总结", "name": "周报"}
        )["data"]

        result = schedule_tools.schedule_list()
        self.assertTrue(result["ok"], result)
        schedules = result["data"]["schedules"]
        match = [item for item in schedules if item["id"] == created["id"]]
        self.assertEqual(len(match), 1)
        item = match[0]
        self.assertEqual(item["name"], "周报")
        self.assertEqual(item["cron"], "0 9 * * 1")
        self.assertTrue(item["enabled"])
        self.assertEqual(item["next_run_at"], created["next_run_at"])
        self.assertIsNone(item["last_run_at"])

    def test_delete_removes_from_list(self) -> None:
        created = schedule_tools.schedule_create(
            {"cron": "* * * * *", "prompt": "待删除"}
        )["data"]

        result = schedule_tools.schedule_delete({"id": created["id"]})
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["data"]["deleted"])

        listed = schedule_tools.schedule_list()["data"]["schedules"]
        self.assertNotIn(created["id"], [item["id"] for item in listed])

        missing = schedule_tools.schedule_delete({"id": created["id"]})
        self.assertFalse(missing["ok"])
        self.assertIn("未找到", missing["message"])


class ScheduleTickTests(ScheduleToolsCase):
    def test_due_schedule_is_fired_after_clock_advances(self) -> None:
        created = schedule_tools.schedule_create(
            {"cron": "* * * * *", "prompt": "每分钟任务"}
        )["data"]
        schedule_id = created["id"]

        # 模拟时钟推进：把 next_run_at 改到过去。
        past = time.time() - 120
        connection = sqlite3.connect(str(self.db_path), timeout=30.0)
        try:
            with connection:
                connection.execute(
                    "UPDATE schedules SET next_run_at = ? WHERE id = ?",
                    (past, schedule_id),
                )
        finally:
            connection.close()

        store = self.store()
        due = store.due(time.time())
        self.assertIn(schedule_id, [item["id"] for item in due])

        fired = store.mark_fired(schedule_id, time.time())
        self.assertIsNotNone(fired)
        self.assertIsNotNone(fired["last_run_at"])
        self.assertGreater(fired["next_run_at"], time.time())
        self.assertEqual(store.due(time.time()), [])


class ScheduleRegistryTests(unittest.TestCase):
    def test_registered_with_permission_flags(self) -> None:
        create = TOOL_REGISTRY["schedule_create"]
        self.assertTrue(create.mutating)
        self.assertTrue(create.confirm_required)
        self.assertIn("每天 8 点", create.description)
        self.assertIn("每 30 分钟", create.description)
        self.assertIn("每周一 9 点", create.description)

        listed = TOOL_REGISTRY["schedule_list"]
        self.assertFalse(listed.mutating)

        delete = TOOL_REGISTRY["schedule_delete"]
        self.assertTrue(delete.mutating)
        self.assertTrue(delete.confirm_required)


if __name__ == "__main__":
    unittest.main()
