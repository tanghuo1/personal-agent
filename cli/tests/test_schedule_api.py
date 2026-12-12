"""Schedule API: validation, CRUD, and enabling/disabling due rows."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from starlette.testclient import TestClient

from daemon.server import create_app


class ScheduleApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        data_dir = Path(self.temp.name)
        self.app = create_app(
            {
                "data_dir": data_dir,
                "web_dir": data_dir / "missing-web",
                # 测试里不要让后台 tick 抢在断言前触发。
                "schedule_tick_seconds": 3600,
            }
        )
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.daemon = self.app.state.daemon
        self.headers = {"X-PA-Token": self.daemon.token}

    def _create(self, cron: str = "* * * * *", **overrides):
        body = {
            "sessionId": "s1",
            "prompt": "定时提醒",
            "cron": cron,
            **overrides,
        }
        return self.client.post(
            "/api/schedules", json=body, headers=self.headers
        )

    def test_invalid_cron_returns_400_with_segment_name(self) -> None:
        response = self._create("60 * * * *")
        self.assertEqual(response.status_code, 400)
        self.assertIn("minute", response.json()["error"])

        response = self._create("* * * *")
        self.assertEqual(response.status_code, 400)
        self.assertIn("5 段", response.json()["error"])

    def test_valid_create_returns_201_and_next_run(self) -> None:
        response = self._create()
        self.assertEqual(response.status_code, 201)
        schedule = response.json()["schedule"]
        self.assertTrue(schedule["id"])
        self.assertEqual(schedule["sessionId"], "s1")
        self.assertEqual(schedule["prompt"], "定时提醒")
        self.assertEqual(schedule["cron"], "* * * * *")
        self.assertTrue(schedule["enabled"])
        self.assertIsInstance(schedule["nextRunAt"], float)
        self.assertGreater(schedule["nextRunAt"], time.time() - 1)
        self.assertIsNone(schedule["lastRunAt"])

    def test_patch_disable_removes_from_due(self) -> None:
        created = self._create().json()["schedule"]
        due_before = self.daemon.schedules.due(time.time() + 120)
        self.assertIn(created["id"], [item["id"] for item in due_before])

        response = self.client.patch(
            f"/api/schedules/{created['id']}",
            json={"enabled": False},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 200)
        patched = response.json()["schedule"]
        self.assertFalse(patched["enabled"])
        self.assertIsNone(patched["nextRunAt"])

        due_after = self.daemon.schedules.due(time.time() + 120)
        self.assertNotIn(created["id"], [item["id"] for item in due_after])

        # 重新启用后回到 due 集合（next_run 从 now 重新计算）。
        response = self.client.patch(
            f"/api/schedules/{created['id']}",
            json={"enabled": True},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["schedule"]["enabled"])

    def test_patch_invalid_cron_returns_400(self) -> None:
        created = self._create().json()["schedule"]
        response = self.client.patch(
            f"/api/schedules/{created['id']}",
            json={"cron": "bad cron"},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("cron", response.json()["error"])

    def test_delete_removes_from_get(self) -> None:
        created = self._create().json()["schedule"]
        listed = self.client.get("/api/schedules", headers=self.headers).json()
        self.assertIn(created["id"], [item["id"] for item in listed["schedules"]])

        response = self.client.delete(
            f"/api/schedules/{created['id']}", headers=self.headers
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["deleted"], created["id"])

        listed = self.client.get("/api/schedules", headers=self.headers).json()
        self.assertNotIn(created["id"], [item["id"] for item in listed["schedules"]])

        missing = self.client.delete(
            f"/api/schedules/{created['id']}", headers=self.headers
        )
        self.assertEqual(missing.status_code, 404)

    def test_requires_token(self) -> None:
        self.assertEqual(self.client.get("/api/schedules").status_code, 401)
        response = self.client.post(
            "/api/schedules",
            json={"sessionId": "s1", "prompt": "x", "cron": "* * * * *"},
        )
        self.assertEqual(response.status_code, 401)


if __name__ == "__main__":
    unittest.main()