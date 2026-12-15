"""L7 用量上限：默认不限、80% 通知一次、100% 对话入口提示。"""

from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from agent import usage_limits
from daemon import notifications


class UsageLimitsCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="pa-usage-limits-")
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        self.env = mock.patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.data_dir),
                "USAGE_DAILY_LIMIT": "",
                "USAGE_MONTHLY_LIMIT": "",
                "PUSH_CHANNELS": "",
                "QUIET_HOURS": "",
                "NOTIFY_DESKTOP": "0",
                "MAIL_ACCOUNTS": "",
            },
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def set_limits(self, daily: str = "", monthly: str = "") -> None:
        os.environ["USAGE_DAILY_LIMIT"] = daily
        os.environ["USAGE_MONTHLY_LIMIT"] = monthly

    def notifications_snapshot(self) -> list[dict]:
        try:
            return notifications.list_notifications()
        except Exception:  # noqa: BLE001 - 没写通知表时视为空
            return []


class UsageLimitsTests(UsageLimitsCase):
    def test_default_empty_means_unlimited(self) -> None:
        self.assertEqual(usage_limits.get_limits(), (None, None))

        status = usage_limits.record_usage(123456, now=date(2026, 12, 15))

        self.assertIsNone(status["daily_limit"])
        self.assertIsNone(status["monthly_limit"])
        self.assertIsNone(usage_limits.check_before_chat(now=date(2026, 12, 15)))
        self.assertFalse(usage_limits.usage_file().exists())
        self.assertEqual(self.notifications_snapshot(), [])

    def test_eighty_percent_notifies_once(self) -> None:
        self.set_limits(daily="1000")
        day = date(2026, 12, 15)

        first = usage_limits.record_usage(500, now=day)
        self.assertEqual(first["daily_used"], 500)
        self.assertEqual(self.notifications_snapshot(), [])

        second = usage_limits.record_usage(300, now=day)
        self.assertEqual(second["daily_used"], 800)
        listed = self.notifications_snapshot()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["source"], "usage_limit")
        self.assertIn("80%", listed[0]["title"])
        self.assertIn("800/1000", listed[0]["body"])

        usage_limits.record_usage(100, now=day)
        self.assertEqual(len(self.notifications_snapshot()), 1)

    def test_eighty_percent_monthly_notifies_once(self) -> None:
        self.set_limits(monthly="2000")
        day = date(2026, 12, 15)

        usage_limits.record_usage(1600, now=day)
        self.assertEqual(len(self.notifications_snapshot()), 1)

        usage_limits.record_usage(100, now=day)
        self.assertEqual(len(self.notifications_snapshot()), 1)

    def test_hundred_percent_returns_readable_chat_hint(self) -> None:
        self.set_limits(daily="1000")
        day = date(2026, 12, 15)

        usage_limits.record_usage(999, now=day)
        self.assertIsNone(usage_limits.check_before_chat(now=day))

        usage_limits.record_usage(1, now=day)
        hint = usage_limits.check_before_chat(now=day)

        self.assertIsNotNone(hint)
        assert hint is not None
        self.assertIn("新对话", hint)
        self.assertIn("1000/1000", hint)
        self.assertIn("USAGE_DAILY_LIMIT", hint)
        self.assertIn("上限", hint)
        # 80% 通知只发一次（即使 100% 提示重复检查也不重复通知）。
        self.assertEqual(len(self.notifications_snapshot()), 1)

    def test_hundred_percent_monthly_hint(self) -> None:
        self.set_limits(monthly="500")
        day = date(2026, 12, 15)

        usage_limits.record_usage(500, now=day)
        hint = usage_limits.check_before_chat(now=day)

        self.assertIsNotNone(hint)
        assert hint is not None
        self.assertIn("USAGE_MONTHLY_LIMIT", hint)
        self.assertIn("500/500", hint)

    def test_limit_resets_next_day(self) -> None:
        self.set_limits(daily="100")
        usage_limits.record_usage(100, now=date(2026, 12, 15))
        self.assertIsNotNone(
            usage_limits.check_before_chat(now=date(2026, 12, 15))
        )
        self.assertIsNone(usage_limits.check_before_chat(now=date(2026, 12, 16)))

    def test_llm_usage_recording_updates_ledger_when_limited(self) -> None:
        from agent import llm

        self.set_limits(daily="1000")
        fake_response = {
            "usage": {
                "prompt_tokens": 400,
                "completion_tokens": 400,
                "total_tokens": 800,
            }
        }
        llm._record_usage(fake_response)

        status = usage_limits.get_status()
        self.assertEqual(status["daily_used"], 800)
        self.assertEqual(len(self.notifications_snapshot()), 1)

    def test_cli_once_entry_returns_readable_hint_at_hundred_percent(self) -> None:
        from cli import app

        self.set_limits(daily="100")
        usage_limits.record_usage(100)
        buffer = io.StringIO()
        with mock.patch.object(app, "_is_configured", return_value=True), mock.patch.object(
            app, "_run_round"
        ) as run_round, contextlib.redirect_stdout(buffer):
            code = app._run_once("你好", None)

        self.assertEqual(code, 1)
        self.assertIn("USAGE_DAILY_LIMIT", buffer.getvalue())
        self.assertIn("新对话", buffer.getvalue())
        run_round.assert_not_called()


if __name__ == "__main__":
    unittest.main()
