"""本地自动化循环（daemon/automation.py）测试。

所有用例只读写临时目录、mock 三个工具函数，不发起网络请求、不调模型。
cron 调度用可控的 now_fn 驱动，不依赖真实时间。
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from agent import config as agent_config
from daemon.automation import (
    KIND_BRIEFING,
    KIND_GATEWAY_CHECK,
    KIND_WATCH_CHECK,
    WATCHES_FILENAME,
    AutomationRunner,
)
from daemon.schedule import parse_cron

NEVER_CRON = "0 0 30 2 *"  # 语法合法但永不匹配（2 月 30 日）


def _ts(hour: int, minute: int = 0, second: int = 0) -> float:
    return datetime(2026, 1, 1, hour, minute, second).timestamp()


BRIEFING_OK = {
    "ok": True,
    "data": {
        "text": "今天是 2026-01-01 周四\n\n今天 1 件待办、0 个会议、0 封未读",
        "date": "2026-01-01",
        "counts": {"todos": 1, "events": 0, "unread": 0},
    },
    "message": "今天 1 件待办、0 个会议、0 封未读",
}


class AutomationRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agent-automation-")
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = Path(self._tmp.name) / "data"
        self.data_dir.mkdir()
        self.events: list[tuple[str, dict]] = []
        self.now = _ts(7, 59, 30)

    def _now(self) -> float:
        return self.now

    def _on_event(self, kind: str, payload: dict) -> None:
        self.events.append((kind, payload))

    def _make_runner(
        self,
        *,
        briefing: str = NEVER_CRON,
        watch: str = NEVER_CRON,
        gateway: str = NEVER_CRON,
        tick_seconds: float | None = None,
    ) -> AutomationRunner:
        env = {
            "BRIEFING_CRON": briefing,
            "WATCH_CHECK_CRON": watch,
            "GATEWAY_CHECK_CRON": gateway,
        }
        if tick_seconds is not None:
            env["AUTOMATION_TICK_SECONDS"] = str(tick_seconds)
        patcher = patch.dict(os.environ, env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        return AutomationRunner(
            cron_parser=parse_cron,
            now_fn=self._now,
            on_event=self._on_event,
            data_dir=self.data_dir,
        )

    def _write_watch(self, *, enabled: bool = True) -> None:
        (self.data_dir / WATCHES_FILENAME).write_text(
            json.dumps(
                {
                    "watches": [
                        {
                            "id": "w_001",
                            "kind": "file",
                            "target": "/tmp/x",
                            "enabled": enabled,
                            "last_state": "s1",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

    def _tick(self, runner: AutomationRunner) -> int:
        return asyncio.run(runner.tick())

    # ------------------------------------------------------------------
    # 1. 都未到点
    # ------------------------------------------------------------------
    def test_no_task_due_returns_zero(self) -> None:
        """默认 cron，07:59:59 时三条都未到点：不调工具、不发事件。"""
        self._write_watch()
        patcher = patch.dict(
            os.environ,
            {
                "BRIEFING_CRON": "0 8 * * *",
                "WATCH_CHECK_CRON": "0 * * * *",
                "GATEWAY_CHECK_CRON": "30 * * * *",
            },
            clear=False,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.now = _ts(7, 29, 30)
        runner = AutomationRunner(
            cron_parser=parse_cron,
            now_fn=self._now,
            on_event=self._on_event,
            data_dir=self.data_dir,
        )
        self.now = _ts(7, 29, 59)
        with patch("daemon.automation.daily_briefing") as briefing_mock, patch(
            "daemon.automation.watch_check"
        ) as watch_mock, patch(
            "daemon.automation.gateway_health"
        ) as gateway_mock:
            fired = self._tick(runner)
        self.assertEqual(fired, 0)
        briefing_mock.assert_not_called()
        watch_mock.assert_not_called()
        gateway_mock.assert_not_called()
        self.assertEqual(self.events, [])

    # ------------------------------------------------------------------
    # 2. briefing 到点
    # ------------------------------------------------------------------
    def test_briefing_fires_and_emits_event(self) -> None:
        runner = self._make_runner(briefing="* * * * *")
        self.now = _ts(8, 0, 0)
        with patch(
            "daemon.automation.daily_briefing", return_value=BRIEFING_OK
        ) as briefing_mock:
            fired = self._tick(runner)
        self.assertEqual(fired, 1)
        briefing_mock.assert_called_once_with({})
        self.assertEqual(len(self.events), 1)
        kind, payload = self.events[0]
        self.assertEqual(kind, KIND_BRIEFING)
        self.assertIn("今天是 2026-01-01", payload["text"])
        self.assertEqual(payload["date"], "2026-01-01")

        # 下一分钟再次到点前不会重复触发。
        self.events.clear()
        self.now = _ts(8, 0, 30)
        with patch("daemon.automation.daily_briefing") as briefing_mock:
            self.assertEqual(self._tick(runner), 0)
        briefing_mock.assert_not_called()
        self.assertEqual(self.events, [])

    # ------------------------------------------------------------------
    # 3. watch_check 无变化 / 未配置
    # ------------------------------------------------------------------
    def test_watch_check_without_changes_emits_nothing(self) -> None:
        self._write_watch()
        runner = self._make_runner(watch="* * * * *")
        self.now = _ts(8, 0, 0)
        unchanged = {
            "ok": True,
            "data": {"changed": [], "unchanged": 1},
            "message": "检查完成：0 个发生变化，1 个未变化",
        }
        with patch(
            "daemon.automation.watch_check", return_value=unchanged
        ) as watch_mock:
            fired = self._tick(runner)
        self.assertEqual(fired, 0)
        watch_mock.assert_called_once_with({})
        self.assertEqual(self.events, [])

    def test_watch_check_skipped_when_no_watches_configured(self) -> None:
        runner = self._make_runner(watch="* * * * *")
        self.now = _ts(8, 0, 0)
        with patch("daemon.automation.watch_check") as watch_mock:
            fired = self._tick(runner)
        self.assertEqual(fired, 0)
        watch_mock.assert_not_called()
        self.assertEqual(self.events, [])

    # ------------------------------------------------------------------
    # 4. watch_check 有变化
    # ------------------------------------------------------------------
    def test_watch_check_change_emits_event(self) -> None:
        self._write_watch()
        runner = self._make_runner(watch="* * * * *")
        self.now = _ts(8, 0, 0)
        changed = [
            {
                "id": "w_001",
                "kind": "file",
                "target": "/tmp/x",
                "note": "",
            }
        ]
        result = {
            "ok": True,
            "data": {"changed": changed, "unchanged": 0},
            "message": "检查完成：1 个发生变化，0 个未变化",
        }
        with patch("daemon.automation.watch_check", return_value=result):
            fired = self._tick(runner)
        self.assertEqual(fired, 1)
        self.assertEqual(len(self.events), 1)
        kind, payload = self.events[0]
        self.assertEqual(kind, KIND_WATCH_CHECK)
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["changed"], changed)

    # ------------------------------------------------------------------
    # 5. gateway_check：best 不变不触发 / 变化触发 / 新增失败触发
    # ------------------------------------------------------------------
    def test_gateway_check_only_emits_on_best_change_or_new_failure(self) -> None:
        runner = self._make_runner(gateway="* * * * *")

        def response(best: str, models: list[str], failed: list[dict] | None = None):
            failed = failed or []
            ok_items = [
                {"model": name, "ms": 10}
                for name in models
                if name not in {item["model"] for item in failed}
            ]
            return {
                "ok": True,
                "data": {"ok": ok_items, "failed": failed, "best": best},
                "message": "done",
            }

        # 08:00 首次建立基线（全部可用，无失败）：不发事件。
        self.now = _ts(8, 0, 0)
        with patch(
            "daemon.automation.gateway_health",
            return_value=response("m1", ["m1", "m2"]),
        ):
            self.assertEqual(self._tick(runner), 0)
        self.assertEqual(self.events, [])

        # 08:01 best 不变：不触发。
        self.now = _ts(8, 1, 0)
        with patch(
            "daemon.automation.gateway_health",
            return_value=response("m1", ["m1", "m2"]),
        ):
            self.assertEqual(self._tick(runner), 0)
        self.assertEqual(self.events, [])

        # 08:02 best 变为 m2：触发。
        self.now = _ts(8, 2, 0)
        with patch(
            "daemon.automation.gateway_health",
            return_value=response("m2", ["m1", "m2"]),
        ):
            self.assertEqual(self._tick(runner), 1)
        self.assertEqual(len(self.events), 1)
        kind, payload = self.events[0]
        self.assertEqual(kind, KIND_GATEWAY_CHECK)
        self.assertEqual(payload["best"], "m2")
        self.assertEqual(len(payload["failed"]), 0)

        # 08:03 best 不变，但出现新增失败 m1：触发。
        self.events.clear()
        self.now = _ts(8, 3, 0)
        with patch(
            "daemon.automation.gateway_health",
            return_value=response(
                "m2", ["m1", "m2"], [{"model": "m1", "reason": "timeout"}]
            ),
        ):
            self.assertEqual(self._tick(runner), 1)
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.events[0][1]["new_failures"], ["m1"])

        # 08:04 同一失败持续存在、best 不变：不再重复触发。
        self.events.clear()
        self.now = _ts(8, 4, 0)
        with patch(
            "daemon.automation.gateway_health",
            return_value=response(
                "m2", ["m1", "m2"], [{"model": "m1", "reason": "timeout"}]
            ),
        ):
            self.assertEqual(self._tick(runner), 0)
        self.assertEqual(self.events, [])

    # ------------------------------------------------------------------
    # 6. 单任务异常隔离
    # ------------------------------------------------------------------
    def test_task_exception_is_logged_and_other_tasks_continue(self) -> None:
        self._write_watch()
        runner = self._make_runner(
            briefing="* * * * *",
            watch="* * * * *",
            gateway="* * * * *",
        )
        self.now = _ts(8, 0, 0)
        watch_result = {
            "ok": True,
            "data": {
                "changed": [
                    {"id": "w_001", "kind": "file", "target": "/tmp/x", "note": ""}
                ],
                "unchanged": 0,
            },
            "message": "",
        }
        gateway_result = {
            "ok": True,
            "data": {
                "ok": [{"model": "m1", "ms": 5}],
                "failed": [{"model": "m2", "reason": "timeout"}],
                "best": "m1",
            },
            "message": "",
        }
        with patch(
            "daemon.automation.daily_briefing",
            side_effect=RuntimeError("boom"),
        ), patch(
            "daemon.automation.watch_check", return_value=watch_result
        ), patch(
            "daemon.automation.gateway_health", return_value=gateway_result
        ), self.assertLogs("daemon.automation", level="ERROR") as logs:
            fired = self._tick(runner)
        self.assertEqual(fired, 2)
        kinds = [kind for kind, _ in self.events]
        self.assertEqual(kinds, [KIND_WATCH_CHECK, KIND_GATEWAY_CHECK])
        self.assertTrue(any("briefing" in line and "boom" in line for line in logs.output))

    # ------------------------------------------------------------------
    # 7. run() 可被 cancel 干净退出
    # ------------------------------------------------------------------
    def test_run_exits_cleanly_when_cancelled(self) -> None:
        runner = self._make_runner(tick_seconds=0.05)

        async def scenario() -> None:
            task = asyncio.create_task(runner.run())
            await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        asyncio.run(scenario())
        self.assertEqual(self.events, [])

    def test_run_survives_tick_failure(self) -> None:
        """tick 抛异常时循环只记日志，随后仍响应 cancel。"""
        runner = self._make_runner(tick_seconds=0.05)

        async def failing_tick() -> int:
            raise RuntimeError("tick boom")

        async def scenario() -> None:
            with patch.object(runner, "tick", side_effect=failing_tick):
                task = asyncio.create_task(runner.run())
                await asyncio.sleep(0.12)
                self.assertFalse(task.done())
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        with self.assertLogs("daemon.automation", level="ERROR"):
            asyncio.run(scenario())


class AutomationConfigTests(unittest.TestCase):
    def test_defaults_and_env_overrides(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            for key in (
                "AUTOMATION_ENABLED",
                "AUTOMATION_TICK_SECONDS",
                "BRIEFING_CRON",
                "WATCH_CHECK_CRON",
                "GATEWAY_CHECK_CRON",
            ):
                os.environ.pop(key, None)
            self.assertTrue(agent_config.get_automation_enabled())
            self.assertEqual(agent_config.get_automation_tick_seconds(), 60.0)
            self.assertEqual(agent_config.get_briefing_cron(), "0 8 * * *")
            self.assertEqual(agent_config.get_watch_check_cron(), "0 * * * *")
            self.assertEqual(agent_config.get_gateway_check_cron(), "30 * * * *")

        with patch.dict(
            os.environ,
            {
                "AUTOMATION_ENABLED": "0",
                "AUTOMATION_TICK_SECONDS": "15",
                "BRIEFING_CRON": "5 9 * * 1-5",
                "WATCH_CHECK_CRON": "*/10 * * * *",
                "GATEWAY_CHECK_CRON": "0 */2 * * *",
            },
            clear=False,
        ):
            self.assertFalse(agent_config.get_automation_enabled())
            self.assertEqual(agent_config.get_automation_tick_seconds(), 15.0)
            self.assertEqual(agent_config.get_briefing_cron(), "5 9 * * 1-5")
            self.assertEqual(agent_config.get_watch_check_cron(), "*/10 * * * *")
            self.assertEqual(agent_config.get_gateway_check_cron(), "0 */2 * * *")


if __name__ == "__main__":
    unittest.main()
