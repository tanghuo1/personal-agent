"""C2：早报新增「等你批准」「昨天 agent 做了什么」两节 + 早报不静默 + 提示词迁移。"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from daemon import actions as actions_store
from daemon import briefing_preset
from daemon import notifications
from daemon import parked as parked_store
from daemon.schedule import ScheduleStore
from daemon.state import Daemon, DaemonConfig
from daemon.server import create_app
from tools import briefing_tools


_MARKER_SUBJECT = "MARKER_SUBJECT_9f3a"
_MARKER_BODY = "MARKER_BODY_8e2b"
_MARKER_TITLE = "MARKER_TITLE_7d1c"
_MARKER_NAME = "MARKER_NAME_6a4d"
# 拼接构造假密钥，避免明文密钥扫描误报。
_FAKE_SECRET = "sk-" + "A1b2C3d4" * 4


def _mail_ok(messages: list[dict] | None = None) -> dict:
    messages = messages or []
    return {
        "ok": True,
        "data": {"account": "test", "count": len(messages), "messages": messages},
        "message": f"已读取 {len(messages)} 封邮件",
    }


class _C2BriefingCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="c2-briefing-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        env = {
            "DATA_DIR": self.temp.name,
            "PUSH_CHANNELS": "",
            "QUIET_HOURS": "",
            "BARK_KEY": "",
            "NTFY_TOPIC": "",
            "FEISHU_WEBHOOK_URL": "",
            "MAIL_ACCOUNTS": json.dumps(
                [
                    {
                        "name": "fixture",
                        "imap_host": "imap.example.test",
                        "smtp_host": "smtp.example.test",
                        "user": "fixture@example.test",
                        "pass": "secret",
                        "ssl": True,
                    }
                ]
            ),
            "NOTIFY_DESKTOP": "0",
            "OUTBOUND_PROXY": "",
            "MCP_ENABLED": "0",
            "OPENAI_API_KEY": "",
        }
        patcher = mock.patch.dict(os.environ, env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        offline = mock.patch("agent.llm.chat", side_effect=RuntimeError("offline"))
        offline.start()
        self.addCleanup(offline.stop)
        mail = mock.patch("tools.briefing_tools.mail_list", return_value=_mail_ok())
        mail.start()
        self.addCleanup(mail.stop)
        self.db_path = self.root / "daemon" / "events.db"

    def briefing(self, **params) -> dict:
        result = briefing_tools.daily_briefing(params)
        self.assertTrue(result["ok"], result)
        return result["data"]


class BriefingSectionsTests(_C2BriefingCase):
    def test_sections_show_pending_and_yesterday_actions(self) -> None:
        now = time.time()
        parked_store.park_action(
            "mail_send",
            {"to": "张三 <alice@example.com>", "subject": "s", "body": "b"},
            session_id="s1",
            db_path=self.db_path,
            now=now,
            notify=False,
            preview={"summary": "x"},
        )
        parked_store.park_action(
            "calendar_add",
            {"title": "周会", "start": "2026-12-15T09:00"},
            session_id="s2",
            db_path=self.db_path,
            now=now,
            notify=False,
            preview={"summary": "x"},
        )
        yesterday = datetime(2026, 12, 14, 12, 0).timestamp()
        actions_store.record_action(
            "mail_send", {"to": "a@example.com"}, {"ok": True}, ts=yesterday,
            db_path=self.db_path,
        )
        actions_store.record_action(
            "mail_send", {"to": "b@example.com"}, {"ok": False}, ts=yesterday + 60,
            db_path=self.db_path,
        )
        actions_store.record_action(
            "calendar_add", {"title": "x"}, {"ok": True}, ts=yesterday + 120,
            db_path=self.db_path,
        )

        data = self.briefing(date="2026-12-15")
        text = data["text"]
        self.assertIn("等你批准的 2 件事", text)
        self.assertIn("发邮件", text)
        self.assertIn("a***@example.com", text)
        self.assertIn("加日程", text)
        self.assertIn("天后过期", text)
        self.assertIn("昨天 agent 做了什么", text)
        self.assertIn("mail_send", text)
        self.assertIn("calendar_add", text)
        self.assertIn("error 1", text)
        self.assertIn("cancelled", text)
        self.assertIn("unknown", text)

    def test_sections_empty_without_pending_or_actions(self) -> None:
        data = self.briefing(date="2026-12-15")
        text = data["text"]
        self.assertIn("等你批准的 0 件事", text)
        self.assertIn("没有等你批准的事", text)
        self.assertIn("昨天 agent 做了什么", text)
        self.assertIn("昨天没有操作记录", text)
        self.assertNotIn("发邮件", text)
        self.assertNotIn("加日程", text)

    def test_pending_list_capped_at_five_with_remaining_count_and_24h_flag(self) -> None:
        now = time.time()
        for index in range(7):
            parked_store.park_action(
                "mail_send",
                {"to": f"user{index}@example.com", "subject": f"s{index}", "body": "b"},
                session_id=f"s{index}",
                db_path=self.db_path,
                now=now - (6.5 * 86400 if index == 0 else 0),
                notify=False,
                preview={"summary": "x"},
            )
        data = self.briefing(date="2026-12-15")
        text = data["text"]
        self.assertIn("等你批准的 7 件事", text)
        self.assertIn("24 小时内过期", text)
        self.assertIn("还有 2 条", text)
        listed = [line for line in text.splitlines() if "u***@example.com" in line]
        self.assertEqual(len(listed), 5)

    def test_sections_exclude_external_markers_and_secret(self) -> None:
        now = time.time()
        parked_store.park_action(
            "mail_send",
            {
                "to": f"{_MARKER_NAME} <alice@example.com>",
                "subject": _MARKER_SUBJECT,
                "body": f"{_MARKER_BODY} {_FAKE_SECRET}",
            },
            session_id="s1",
            db_path=self.db_path,
            now=now,
            notify=False,
            preview={"summary": _MARKER_BODY},
        )
        parked_store.park_action(
            "calendar_add",
            {"title": _MARKER_TITLE, "start": "2026-12-15T09:00"},
            session_id="s2",
            db_path=self.db_path,
            now=now,
            notify=False,
            preview={"summary": _MARKER_TITLE},
        )
        yesterday = datetime(2026, 12, 14, 12, 0).timestamp()
        actions_store.record_action(
            "mail_send",
            {"subject": _MARKER_SUBJECT, "body": _MARKER_BODY},
            {"ok": True},
            summary=f"{_MARKER_SUBJECT} {_FAKE_SECRET}",
            target=_MARKER_BODY,
            ts=yesterday,
            db_path=self.db_path,
        )

        data = self.briefing(date="2026-12-15")
        text = data["text"]
        for marker in (
            _MARKER_SUBJECT,
            _MARKER_BODY,
            _MARKER_TITLE,
            _MARKER_NAME,
            _FAKE_SECRET,
            "alice@example.com",
        ):
            self.assertNotIn(marker, text)
        self.assertIn("a***@example.com", text)

    def test_cross_midnight_boundary_and_parked_decided_counts(self) -> None:
        before_midnight = datetime(2026, 12, 14, 23, 59).timestamp()
        after_midnight = datetime(2026, 12, 15, 0, 1).timestamp()
        actions_store.record_action(
            "mail_send", {}, {"ok": True}, ts=before_midnight, db_path=self.db_path
        )
        actions_store.record_action(
            "calendar_add", {}, {"ok": True}, ts=after_midnight, db_path=self.db_path
        )
        now = time.time()
        rejected = parked_store.park_action(
            "mail_send",
            {"to": "a@example.com", "subject": "s", "body": "b"},
            session_id="r1",
            db_path=self.db_path,
            now=now,
            notify=False,
            preview={"summary": "x"},
        )
        expired = parked_store.park_action(
            "mail_send",
            {"to": "b@example.com", "subject": "s", "body": "b"},
            session_id="r2",
            db_path=self.db_path,
            now=now,
            notify=False,
            preview={"summary": "x"},
        )
        other_day = parked_store.park_action(
            "mail_send",
            {"to": "c@example.com", "subject": "s", "body": "b"},
            session_id="r3",
            db_path=self.db_path,
            now=now,
            notify=False,
            preview={"summary": "x"},
        )
        connection = sqlite3.connect(str(self.db_path))
        try:
            connection.execute(
                "UPDATE parked_actions SET status='rejected', decided_at=? WHERE id=?",
                (datetime(2026, 12, 14, 23, 59).timestamp(), rejected["id"]),
            )
            connection.execute(
                "UPDATE parked_actions SET status='expired', decided_at=? WHERE id=?",
                (datetime(2026, 12, 14, 10, 0).timestamp(), expired["id"]),
            )
            connection.execute(
                "UPDATE parked_actions SET status='rejected', decided_at=? WHERE id=?",
                (after_midnight, other_day["id"]),
            )
            connection.commit()
        finally:
            connection.close()

        text_15 = self.briefing(date="2026-12-15")["text"]
        self.assertIn("mail_send", text_15)
        self.assertNotIn("calendar_add", text_15)
        self.assertIn("昨天被拒绝 1 条", text_15)
        self.assertIn("过期 1 条", text_15)

        text_16 = self.briefing(date="2026-12-16")["text"]
        self.assertIn("calendar_add", text_16)
        self.assertNotIn("mail_send", text_16)
        self.assertIn("昨天被拒绝 1 条", text_16)
        self.assertIn("过期 0 条", text_16)

    def test_pending_action_counted_as_queued_separately_from_unknown(self) -> None:
        yesterday = datetime(2026, 12, 14, 12, 0).timestamp()
        actions_store.record_action(
            "mail_send",
            {"to": "queued@example.com", "subject": "s", "body": "b"},
            {"ok": True, "data": {"queue_id": "q1"}},
            result_status="pending",
            ts=yesterday,
            db_path=self.db_path,
        )
        actions_store.record_action(
            "mail_send",
            {"to": "unknown@example.com", "subject": "s", "body": "b"},
            {"ok": False},
            result_status="unknown",
            ts=yesterday + 60,
            db_path=self.db_path,
        )

        text = self.briefing(date="2026-12-15")["text"]
        self.assertIn("排队中 1 条", text)
        self.assertIn("unknown 1 条", text)
        self.assertIn("error 0 条", text)
        self.assertIn("cancelled（撤回）0 条", text)

    def test_unrecognized_result_status_counted_as_unknown(self) -> None:
        yesterday = datetime(2026, 12, 14, 12, 0).timestamp()
        actions_store.record_action(
            "mail_send",
            {"to": "weird@example.com", "subject": "s", "body": "b"},
            {"ok": False},
            result_status="mystery",
            ts=yesterday,
            db_path=self.db_path,
        )

        text = self.briefing(date="2026-12-15")["text"]
        self.assertIn("排队中 0 条", text)
        self.assertIn("unknown 1 条", text)

    def test_missing_db_or_tables_no_error_and_no_create(self) -> None:
        data = self.briefing(date="2026-12-15")
        self.assertIn("等你批准的 0 件事", data["text"])
        self.assertFalse(self.db_path.exists(), "早报不应创建 events.db")

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(self.db_path))
        try:
            connection.execute("CREATE TABLE unrelated (id TEXT)")
            connection.commit()
        finally:
            connection.close()

        data = self.briefing(date="2026-12-15")
        self.assertIn("等你批准的 0 件事", data["text"])
        connection = sqlite3.connect(str(self.db_path))
        try:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
        finally:
            connection.close()
        self.assertIn("unrelated", tables)
        self.assertNotIn("parked_actions", tables)
        self.assertNotIn("actions", tables)


class _Recorder:
    def __init__(self, reply: str) -> None:
        self.reply = reply

    def __call__(self, text: str, **kwargs):
        callbacks = kwargs.get("callbacks")
        if callbacks is not None:
            callbacks.fire_chunk(self.reply)
        return self.reply


class BriefingNotQuietWithPendingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="c2-quiet-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        env = {
            "DATA_DIR": self.temp.name,
            "PUSH_CHANNELS": "",
            "QUIET_HOURS": "",
            "BARK_KEY": "",
            "NTFY_TOPIC": "",
            "FEISHU_WEBHOOK_URL": "",
            "MAIL_ACCOUNTS": json.dumps(
                [
                    {
                        "name": "fixture",
                        "imap_host": "imap.example.test",
                        "smtp_host": "smtp.example.test",
                        "user": "fixture@example.test",
                        "pass": "secret",
                        "ssl": True,
                    }
                ]
            ),
            "NOTIFY_DESKTOP": "0",
            "OUTBOUND_PROXY": "",
            "MCP_ENABLED": "0",
            "OPENAI_API_KEY": "",
        }
        patcher = mock.patch.dict(os.environ, env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.recorder = _Recorder("今日无事")
        agent_patch = mock.patch(
            "daemon.runtime.run_agent", side_effect=self.recorder
        )
        agent_patch.start()
        self.addCleanup(agent_patch.stop)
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

    def _wait_for(self, predicate, timeout: float = 5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.02)
        self.fail("等待条件超时")

    def test_single_pending_keeps_quiet_reply_notification_unsilent(self) -> None:
        response = self.client.put(
            "/api/briefing-preset",
            json={"enabled": True, "time": "08:00"},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        schedule = response.json()["schedule"]
        parked_store.park_action(
            "mail_send",
            {"to": "a@example.com", "subject": "s", "body": "b"},
            session_id="s1",
            db_path=self.daemon.store.db_path,
            notify=False,
            preview={"summary": "x"},
        )
        with mock.patch.object(notifications, "dispatch_push") as push:
            fired = asyncio.run(
                self.daemon.tick_schedules(now=time.time() + 2 * 86400)
            )
            self.assertEqual(fired, 1)
            rows = self._wait_for(lambda: notifications.list_notifications())
            push.assert_called_once()
        row = rows[0]
        self.assertEqual(row["schedule_id"], schedule["id"])
        self.assertIs(row["silent"], False)


class PresetPromptMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="c2-prompt-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        env = {
            "DATA_DIR": self.temp.name,
            "PUSH_CHANNELS": "",
            "QUIET_HOURS": "",
            "NOTIFY_DESKTOP": "0",
            "OPENAI_API_KEY": "",
        }
        patcher = mock.patch.dict(os.environ, env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.db_path = self.root / "daemon" / "events.db"
        self.store = ScheduleStore(self.db_path)

    def test_daemon_startup_updates_legacy_prompt_only(self) -> None:
        old_prompt = briefing_preset.PRESET_PROMPT
        # 模拟上一版的 PRESET_PROMPT 文案。
        legacy = (
            "请调用 daily_briefing 工具生成今天的早报，并按「有事才说」的规则回复：\n"
            "- 如果今天没有任何待办、日程或未读邮件，只回复：今日无事\n"
            "- 否则用简洁的中文说明今天需要关注的事（待办、日程、未读邮件）。\n"
            "不要编造信息。"
        )
        self.assertNotEqual(old_prompt, legacy)
        enabled_row = self.store.create(
            "daily-briefing",
            legacy,
            "30 7 * * *",
            name="每日早报",
            created_by="user",
            source=briefing_preset.PRESET_SOURCE,
            now=time.time() - 100,
        )
        disabled_row = self.store.create(
            "daily-briefing",
            legacy,
            "15 9 * * *",
            enabled=False,
            name="每日早报",
            created_by="user",
            source=briefing_preset.PRESET_SOURCE,
            now=time.time() - 100,
        )
        custom_row = self.store.create(
            "daily-briefing",
            "我自己改过的提示词",
            "0 8 * * *",
            name="每日早报",
            created_by="user",
            source=briefing_preset.PRESET_SOURCE,
            now=time.time() - 100,
        )

        Daemon(DaemonConfig(data_dir=self.root))

        updated = self.store.get(enabled_row["id"])
        self.assertEqual(updated["prompt"], briefing_preset.PRESET_PROMPT)
        self.assertIs(updated["enabled"], True)
        self.assertEqual(updated["cron"], "30 7 * * *")
        self.assertEqual(updated["next_run_at"], enabled_row["next_run_at"])
        self.assertIn("今日无事", updated["prompt"])
        self.assertIn("有事才说", updated["prompt"])
        self.assertIn("待批准", updated["prompt"])

        closed = self.store.get(disabled_row["id"])
        self.assertEqual(closed["prompt"], briefing_preset.PRESET_PROMPT)
        self.assertIs(closed["enabled"], False)
        self.assertEqual(closed["cron"], "15 9 * * *")
        self.assertIsNone(closed["next_run_at"])

        custom = self.store.get(custom_row["id"])
        self.assertEqual(custom["prompt"], "我自己改过的提示词")

        # 重复启动不重复改。
        calls: list[tuple] = []
        original_update = ScheduleStore.update

        def counting_update(store_self, schedule_id, *args, **kwargs):
            calls.append((schedule_id, kwargs))
            return original_update(store_self, schedule_id, *args, **kwargs)

        with mock.patch.object(ScheduleStore, "update", counting_update):
            Daemon(DaemonConfig(data_dir=self.root))
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
