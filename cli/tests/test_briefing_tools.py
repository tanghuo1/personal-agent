"""阶段 D′ D4 早报工具测试。

所有用例只读写临时 ``DATA_DIR``；邮件一律 mock，不访问任何在线服务。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from agent import memory
from tools import briefing_tools, calendar_tools


def _todo(todo_id: str, text: str, status: str = "pending") -> dict:
    return {
        "id": todo_id,
        "text": text,
        "created_at": "2026-12-01T08:00:00",
        "status": status,
    }


def _mail_message(uid: int, sender: str, subject: str) -> dict:
    return {
        "uid": uid,
        "from": sender,
        "subject": subject,
        "date": "2026-12-14T08:00:00",
        "seen": False,
    }


def _mail_ok(messages: list[dict]) -> dict:
    """构造与 mail_list 一致的 ok 结果。"""
    return {
        "ok": True,
        "data": {"account": "test", "count": len(messages), "messages": messages},
        "message": f"已读取 {len(messages)} 封邮件",
    }


class BriefingCase(unittest.TestCase):
    """为每个用例准备独立的临时数据目录。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agent-briefing-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        env = patch.dict(os.environ, {"DATA_DIR": self._tmp.name}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        # 默认不配置邮箱，避免任何真实网络访问；需要邮件的用例自行 patch。
        no_mail = patch.dict(os.environ, {"MAIL_ACCOUNTS": ""}, clear=False)
        no_mail.start()
        self.addCleanup(no_mail.stop)
        # M9：早报会尝试调用模型成文；旧用例只关心模板 text，统一让它快速失败。
        offline = patch("agent.llm.chat", side_effect=RuntimeError("offline in tests"))
        offline.start()
        self.addCleanup(offline.stop)

    def seed_todos(self, todos: list[dict]) -> None:
        memory.save_todos(todos)

    def add_event(self, title: str, start: str) -> None:
        result = calendar_tools.calendar_add({"title": title, "start": start})
        self.assertTrue(result["ok"], result)

    def briefing(self, **params) -> dict:
        return briefing_tools.daily_briefing(params)


# ---------------------------------------------------------------------------
# 1. 待办 2 + 日程 1 + 邮件 3
# ---------------------------------------------------------------------------
class FullBriefingTests(BriefingCase):
    def test_all_sections_and_counts(self) -> None:
        self.seed_todos(
            [
                _todo("todo_001", "买牛奶"),
                _todo("todo_002", "写周报"),
                _todo("todo_003", "已完成的事", status="done"),
            ]
        )
        self.add_event("项目周会", "2020-01-02T09:00")
        messages = [
            _mail_message(3, "张三 <a@example.com>", "上午开会"),
            _mail_message(2, "李四 <b@example.com>", "月度报表"),
            _mail_message(1, "王五 <c@example.com>", "周末聚餐"),
        ]

        with patch(
            "tools.briefing_tools.mail_list", return_value=_mail_ok(messages)
        ):
            result = self.briefing(date="2020-01-02")

        self.assertTrue(result["ok"], result)
        data = result["data"]
        self.assertEqual(data["date"], "2020-01-02")
        self.assertEqual(
            data["counts"], {"todos": 2, "events": 1, "unread": 3}
        )

        text = data["text"]
        self.assertIn("今天是 2020-01-02", text)
        self.assertIn("待办（2 件）", text)
        self.assertIn("买牛奶", text)
        self.assertIn("写周报", text)
        self.assertNotIn("已完成的事", text)
        self.assertIn("项目周会", text)
        self.assertIn("未读邮件（3 封）", text)
        self.assertIn("张三", text)
        self.assertIn("今天 2 件待办、1 个会议、3 封未读", text)

    def test_include_mail_false_skips_mail_section(self) -> None:
        self.seed_todos([_todo("todo_001", "买牛奶")])

        with patch(
            "tools.briefing_tools.mail_list", return_value=_mail_ok([])
        ) as mocked:
            result = self.briefing(include_mail=False)

        self.assertTrue(result["ok"], result)
        mocked.assert_not_called()
        self.assertEqual(result["data"]["counts"]["unread"], 0)
        self.assertNotIn("未读邮件", result["data"]["text"])


# ---------------------------------------------------------------------------
# 2. 全空
# ---------------------------------------------------------------------------
class EmptyBriefingTests(BriefingCase):
    def test_empty_sections_show_none(self) -> None:
        with patch(
            "tools.briefing_tools.mail_list", return_value=_mail_ok([])
        ):
            result = self.briefing()

        self.assertTrue(result["ok"], result)
        text = result["data"]["text"]
        self.assertIn("没有待办", text)
        self.assertIn("今天没有安排", text)
        self.assertIn("没有未读邮件", text)
        self.assertEqual(
            result["data"]["counts"], {"todos": 0, "events": 0, "unread": 0}
        )


# ---------------------------------------------------------------------------
# 3. 邮箱未配置
# ---------------------------------------------------------------------------
class MailNotConfiguredTests(BriefingCase):
    def test_mail_not_configured_section(self) -> None:
        result = self.briefing()

        self.assertTrue(result["ok"], result)
        text = result["data"]["text"]
        self.assertIn("邮箱未配置", text)
        self.assertEqual(result["data"]["counts"]["unread"], 0)

    def test_mail_not_configured_from_tool_result(self) -> None:
        failure = {
            "ok": False,
            "data": {},
            "message": "邮箱未配置：请先在环境变量 MAIL_ACCOUNTS 中填写邮箱账号",
        }
        with patch("tools.briefing_tools.mail_list", return_value=failure):
            result = self.briefing()

        self.assertTrue(result["ok"], result)
        self.assertIn("邮箱未配置", result["data"]["text"])


# ---------------------------------------------------------------------------
# 4. mail_list 抛异常
# ---------------------------------------------------------------------------
class MailFailureTests(BriefingCase):
    def test_mail_exception_only_affects_mail_section(self) -> None:
        self.seed_todos([_todo("todo_001", "买牛奶")])

        with patch(
            "tools.briefing_tools.mail_list",
            side_effect=RuntimeError("network down"),
        ):
            result = self.briefing()

        self.assertTrue(result["ok"], result)
        data = result["data"]
        text = data["text"]
        self.assertIn("邮件读取失败", text)
        self.assertIn("买牛奶", text)
        self.assertEqual(data["counts"]["todos"], 1)
        self.assertEqual(data["counts"]["unread"], 0)


# ---------------------------------------------------------------------------
# 5. date 传昨天
# ---------------------------------------------------------------------------
class DateParameterTests(BriefingCase):
    def test_yesterday_events_are_used(self) -> None:
        yesterday = date.today() - timedelta(days=1)
        self.add_event("昨天的会议", f"{yesterday.isoformat()}T09:00")
        self.add_event("今天的会议", f"{date.today().isoformat()}T09:00")

        with patch(
            "tools.briefing_tools.mail_list", return_value=_mail_ok([])
        ):
            result = self.briefing(date=yesterday.isoformat())

        self.assertTrue(result["ok"], result)
        data = result["data"]
        self.assertEqual(data["date"], yesterday.isoformat())
        self.assertEqual(data["counts"]["events"], 1)
        self.assertIn("昨天的会议", data["text"])
        self.assertNotIn("今天的会议", data["text"])

    def test_invalid_date_fails(self) -> None:
        result = self.briefing(date="2026-13-40")
        self.assertFalse(result["ok"], result)
        self.assertIn("YYYY-MM-DD", result["message"])


# ---------------------------------------------------------------------------
# 6. /briefing 命令
# ---------------------------------------------------------------------------
class BriefingCommandTests(BriefingCase):
    def test_command_output_contains_date_line(self) -> None:
        from cli.commands import CommandContext, cmd_briefing

        self.seed_todos([_todo("todo_001", "买牛奶")])

        with patch(
            "tools.briefing_tools.mail_list", return_value=_mail_ok([])
        ):
            outcome = cmd_briefing(CommandContext())

        self.assertIn("今天是", outcome.output)
        self.assertIn("买牛奶", outcome.output)
        # 非 TTY 场景不应出现 ANSI 控制码。
        self.assertNotIn("\x1b[", outcome.output)

    def test_command_accepts_date_argument(self) -> None:
        from cli.commands import CommandContext, cmd_briefing

        with patch(
            "tools.briefing_tools.mail_list", return_value=_mail_ok([])
        ):
            outcome = cmd_briefing(CommandContext(), "2020-01-02")

        self.assertIn("今天是 2020-01-02", outcome.output)


if __name__ == "__main__":
    unittest.main()
