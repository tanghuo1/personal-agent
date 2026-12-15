"""M10 跟进提醒测试：邮件跟进 / 30 分钟内日程 / 过期待办 / 24 小时去重。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from agent import config as agent_config
from agent import memory
from daemon import notifications
from daemon.automation import KIND_FOLLOWUP_CHECK, AutomationRunner
from daemon.schedule import parse_cron
from tools import calendar_tools


class FollowupCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agent-followup-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.now = datetime(2026, 12, 15, 10, 0, 0)
        env = patch.dict(
            os.environ,
            {
                "DATA_DIR": self._tmp.name,
                "MAIL_ACCOUNTS": "",
                "PUSH_CHANNELS": "",
                "QUIET_HOURS": "",
                "BARK_KEY": "",
                "NTFY_TOPIC": "",
                "FEISHU_WEBHOOK_URL": "",
                "NOTIFY_DESKTOP": "0",
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("FOLLOWUP_DAYS", None)
        os.environ.pop("FOLLOWUP_CRON", None)

    def _make_runner(self) -> AutomationRunner:
        return AutomationRunner(
            cron_parser=parse_cron,
            now_fn=lambda: self.now.timestamp(),
            on_event=lambda kind, payload: None,
            data_dir=self.root,
            briefing_cron="0 0 30 2 *",
            watch_check_cron="0 0 30 2 *",
            gateway_check_cron="0 0 30 2 *",
            calendar_sync_cron="0 0 30 2 *",
        )

    def _seed(self, *, with_calendar: bool = True, with_todo: bool = True) -> None:
        # 4 天前发出的邮件（默认 FOLLOWUP_DAYS=3）。
        sent_at = self.now - timedelta(days=4)
        (self.root / "mail_sent.jsonl").write_text(
            json.dumps(
                {"to": ["bob@example.com"], "at": sent_at.isoformat(timespec="seconds")},
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        if with_calendar:
            start = self.now + timedelta(minutes=20)
            added = calendar_tools.calendar_add(
                {"title": "客户电话会", "start": start.isoformat(timespec="seconds")}
            )
            self.assertTrue(added["ok"], added)
        if with_todo:
            memory.save_todos(
                [
                    {
                        "id": "todo_001",
                        "text": "提交季度报表",
                        "created_at": "2026-12-01T08:00:00",
                        "status": "pending",
                        "due": (self.now - timedelta(days=1)).isoformat(timespec="seconds"),
                    },
                    {
                        "id": "todo_002",
                        "text": "已完成但过期",
                        "created_at": "2026-12-01T08:00:00",
                        "status": "done",
                        "due": (self.now - timedelta(days=2)).isoformat(timespec="seconds"),
                    },
                ]
            )

    def test_default_cron_is_every_15_minutes(self) -> None:
        self.assertEqual(agent_config.get_followup_cron(), "*/15 * * * *")
        self.assertEqual(agent_config.get_followup_days(), 3)

    def test_emits_mail_calendar_and_todo_reminders_once(self) -> None:
        self._seed()
        runner = self._make_runner()

        event = runner._run_followup_check()
        self.assertIsNotNone(event)
        kind, payload = event
        self.assertEqual(kind, KIND_FOLLOWUP_CHECK)
        self.assertEqual(payload["count"], 3)
        keys = {item["key"] for item in payload["items"]}
        self.assertIn("mail:bob@example.com", keys)
        self.assertTrue(any(key.startswith("calendar:") for key in keys))
        self.assertIn("todo:todo_001", keys)

        listed = notifications.list_notifications(limit=50)
        self.assertEqual(len(listed), 3)
        sources = {item["source"] for item in listed}
        self.assertEqual(sources, {"followup"})
        bodies = "\n".join(item["body"] for item in listed)
        self.assertIn("bob@example.com", bodies)
        self.assertIn("客户电话会", bodies)
        self.assertIn("提交季度报表", bodies)
        self.assertNotIn("已完成但过期", bodies)

        # 第二次检查：全部在 24 小时去重窗口内，不重复提醒、不重复通知。
        self.now = self.now + timedelta(minutes=15)
        second = runner._run_followup_check()
        self.assertIsNone(second)
        self.assertEqual(len(notifications.list_notifications(limit=50)), 3)

    def test_recent_sent_mail_is_not_reminded(self) -> None:
        (self.root / "mail_sent.jsonl").write_text(
            json.dumps(
                {
                    "to": ["alice@example.com"],
                    "at": (self.now - timedelta(days=1)).isoformat(timespec="seconds"),
                }
            )
            + "\n",
            encoding="utf-8",
        )
        runner = self._make_runner()
        self.assertIsNone(runner._run_followup_check())

    def test_followup_task_triggered_by_tick(self) -> None:
        self._seed(with_calendar=False, with_todo=False)
        events: list[tuple[str, dict]] = []
        clock = {"now": self.now - timedelta(minutes=1)}
        runner = AutomationRunner(
            cron_parser=parse_cron,
            now_fn=lambda: clock["now"].timestamp(),
            on_event=lambda kind, payload: events.append((kind, payload)),
            data_dir=self.root,
            briefing_cron="0 0 30 2 *",
            watch_check_cron="0 0 30 2 *",
            gateway_check_cron="0 0 30 2 *",
            calendar_sync_cron="0 0 30 2 *",
        )
        clock["now"] = self.now
        import asyncio

        fired = asyncio.run(runner.tick())
        self.assertEqual(fired, 1)
        self.assertEqual(events[0][0], KIND_FOLLOWUP_CHECK)
        self.assertEqual(events[0][1]["count"], 1)


if __name__ == "__main__":
    unittest.main()
