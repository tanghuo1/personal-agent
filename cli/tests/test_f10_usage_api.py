"""阶段 E · F10：GET /api/usage 用量接口与 80% 每天一次通知。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

from agent import usage_limits
from daemon import notifications
from daemon.server import create_app


class _UsageApiCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="f10-usage-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        env = {
            "DATA_DIR": self.temp.name,
            "USAGE_DAILY_LIMIT": "",
            "USAGE_MONTHLY_LIMIT": "",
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
        self.headers = {"X-PA-Token": self.app.state.daemon.token}
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)

    def set_limits(self, daily: str = "", monthly: str = "") -> None:
        os.environ["USAGE_DAILY_LIMIT"] = daily
        os.environ["USAGE_MONTHLY_LIMIT"] = monthly

    def usage_notifications(self) -> list[dict]:
        try:
            return [
                item
                for item in notifications.list_notifications()
                if item.get("source") == usage_limits.NOTIFICATION_SOURCE
            ]
        except Exception:  # noqa: BLE001 - 没写通知表时视为空
            return []


class UsageApiTests(_UsageApiCase):
    def test_usage_without_limits_reports_zero_and_no_notification(self) -> None:
        usage_limits.record_usage(5000)

        response = self.client.get("/api/usage", headers=self.headers)

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["daily_used"], 0)
        self.assertEqual(payload["monthly_used"], 0)
        self.assertIsNone(payload["daily_limit"])
        self.assertIsNone(payload["monthly_limit"])
        self.assertEqual(payload["models"], [])
        self.assertEqual(self.usage_notifications(), [])

    def test_usage_reports_today_month_limits_and_models(self) -> None:
        self.set_limits(daily="1000", monthly="5000")
        today = date.today()
        yesterday = today - timedelta(days=1)
        usage_limits.record_usage(300, now=today.isoformat(), model="model-a")
        usage_limits.record_usage(200, now=today.isoformat(), model="model-b")
        usage_limits.record_usage(400, now=yesterday.isoformat(), model="model-a")

        response = self.client.get("/api/usage", headers=self.headers)

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["date"], today.isoformat())
        self.assertEqual(payload["month"], today.strftime("%Y-%m"))
        self.assertEqual(payload["daily_used"], 500)
        self.assertEqual(payload["daily_limit"], 1000)
        self.assertEqual(payload["monthly_used"], 900)
        self.assertEqual(payload["monthly_limit"], 5000)
        self.assertAlmostEqual(payload["daily_ratio"], 0.5)
        self.assertAlmostEqual(payload["monthly_ratio"], 0.18)
        models = {row["model"]: row for row in payload["models"]}
        self.assertEqual(set(models), {"model-a", "model-b"})
        self.assertEqual(models["model-a"]["daily_used"], 300)
        self.assertEqual(models["model-a"]["monthly_used"], 700)
        self.assertEqual(models["model-b"]["daily_used"], 200)
        self.assertEqual(models["model-b"]["monthly_used"], 200)

    def test_usage_notifies_at_eighty_percent_once_per_day(self) -> None:
        self.set_limits(daily="1000")
        today = date.today()
        usage_limits.record_usage(500, now=today.isoformat(), model="model-a")
        self.assertEqual(self.usage_notifications(), [])

        # 让台账达到 80% 但清掉 notified 标记，模拟跨进程写入后由接口补发。
        usage_limits.record_usage(300, now=today.isoformat(), model="model-a")
        self.assertEqual(len(self.usage_notifications()), 1)

        usage_limits.record_usage(100, now=today.isoformat(), model="model-a")
        first = self.client.get("/api/usage", headers=self.headers)
        second = self.client.get("/api/usage", headers=self.headers)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(len(self.usage_notifications()), 1)
        self.assertIn("80%", self.usage_notifications()[0]["title"])

    def test_usage_endpoint_triggers_notification_once_when_ledger_written_directly(
        self,
    ) -> None:
        self.set_limits(daily="1000")
        today = date.today()
        day_key = today.isoformat()
        month_key = today.strftime("%Y-%m")
        usage_limits.usage_file().write_text(
            json.dumps(
                {
                    "daily": {day_key: 850},
                    "monthly": {month_key: 850},
                    "models": {day_key: {"model-a": 850}},
                    "notified": {},
                }
            ),
            encoding="utf-8",
        )

        response = self.client.get("/api/usage", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["daily_used"], 850)
        self.assertEqual(len(self.usage_notifications()), 1)

        self.client.get("/api/usage", headers=self.headers)
        self.client.get("/api/usage", headers=self.headers)
        self.assertEqual(len(self.usage_notifications()), 1)

    def test_llm_record_usage_records_model_breakdown(self) -> None:
        from agent import llm

        self.set_limits(daily="1000")
        llm._record_usage(
            {
                "model": "gpt-x",
                "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
            }
        )
        status = usage_limits.get_status()
        self.assertEqual(status["daily_used"], 30)
        self.assertEqual(
            status["models"],
            [{"model": "gpt-x", "daily_used": 30, "monthly_used": 30}],
        )

    def test_usage_below_eighty_percent_does_not_notify(self) -> None:
        self.set_limits(daily="1000", monthly="5000")
        today = date.today()
        usage_limits.record_usage(799, now=today.isoformat(), model="model-a")

        response = self.client.get("/api/usage", headers=self.headers)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.usage_notifications(), [])


if __name__ == "__main__":
    unittest.main()
