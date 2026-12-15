"""H6 自愈任务测试：主模型连续 3 次失败切备用、恢复切回、FALLBACK_MODELS 空不切。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent import config as agent_config
from agent import provider
from daemon import notifications
from daemon.automation import AutomationRunner
from daemon.schedule import parse_cron

NEVER_CRON = "0 0 30 2 *"


def _gateway_result(
    *,
    ok_models: list[str],
    failed_models: list[str],
    best: str | None = None,
) -> dict:
    return {
        "ok": True,
        "data": {
            "ok": [{"model": name, "ms": 10 * (i + 1)} for i, name in enumerate(ok_models)],
            "failed": [{"model": name, "reason": "timeout"} for name in failed_models],
            "best": best if best is not None else (ok_models[0] if ok_models else None),
        },
        "message": "done",
    }


class GatewayFallbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agent-gateway-fallback-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.data_dir = self.root / "data"
        self.data_dir.mkdir()
        self.env_patcher = patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.data_dir),
                "DEFAULT_MODEL": "primary-model",
                "FALLBACK_MODELS": "backup-1,backup-2",
                "PUSH_CHANNELS": "",
                "QUIET_HOURS": "",
                "NOTIFY_DESKTOP": "0",
            },
            clear=False,
        )
        self.env_patcher.start()
        self.addCleanup(self.env_patcher.stop)
        provider.clear_active_model()
        self.addCleanup(provider.clear_active_model)
        self.runner = AutomationRunner(
            cron_parser=parse_cron,
            on_event=lambda kind, payload: None,
            data_dir=self.data_dir,
        )

    def _run(self, result: dict) -> object:
        with patch("daemon.automation.gateway_health", return_value=result):
            return self.runner._run_gateway_check()

    def test_three_consecutive_failures_switch_to_first_available_fallback(self) -> None:
        failing = _gateway_result(
            ok_models=["backup-2", "backup-1"],
            failed_models=["primary-model"],
            best="backup-2",
        )
        # 前两次失败不切换。
        self._run(failing)
        self.assertIsNone(provider.get_active_model())
        self._run(failing)
        self.assertIsNone(provider.get_active_model())

        # 第三次连续失败：切到 FALLBACK_MODELS 里第一个可用模型 backup-1。
        self._run(failing)
        self.assertEqual(provider.get_active_model(), "backup-1")
        rows = notifications.list_notifications()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "gateway_fallback")
        self.assertIn("backup-1", rows[0]["body"])

    def test_recovery_restores_primary_and_notifies(self) -> None:
        failing = _gateway_result(
            ok_models=["backup-1", "backup-2"],
            failed_models=["primary-model"],
            best="backup-1",
        )
        for _ in range(3):
            self._run(failing)
        self.assertEqual(provider.get_active_model(), "backup-1")

        recovered = _gateway_result(
            ok_models=["primary-model", "backup-1"],
            failed_models=[],
            best="primary-model",
        )
        # 连续成功一次：切回主模型（清掉覆盖层，resolve_model 回到配置主模型）。
        self._run(recovered)
        self.assertIsNone(provider.get_active_model())
        self.assertEqual(provider.resolve_model(), "primary-model")
        titles = [row["title"] for row in notifications.list_notifications()]
        self.assertIn("模型已恢复", titles)

    def test_empty_fallback_models_never_switches(self) -> None:
        with patch.dict(os.environ, {"FALLBACK_MODELS": ""}, clear=False):
            failing = _gateway_result(
                ok_models=["backup-1", "backup-2"],
                failed_models=["primary-model"],
                best="backup-1",
            )
            for _ in range(5):
                self._run(failing)
            self.assertEqual(agent_config.get_fallback_models(), ())
        self.assertIsNone(provider.get_active_model())
        self.assertEqual(notifications.list_notifications(), [])

    def test_config_reads_fallback_models(self) -> None:
        self.assertEqual(
            agent_config.get_fallback_models(), ("backup-1", "backup-2")
        )
        with patch.dict(os.environ, {"FALLBACK_MODELS": " a , , b,a "}, clear=False):
            self.assertEqual(agent_config.get_fallback_models(), ("a", "b"))

    def test_no_switch_when_fallback_not_available(self) -> None:
        failing = _gateway_result(
            ok_models=[],
            failed_models=["primary-model", "backup-1", "backup-2"],
            best=None,
        )
        for _ in range(3):
            self._run(failing)
        self.assertIsNone(provider.get_active_model())
        self.assertEqual(notifications.list_notifications(), [])


class WindowsTasksScriptTests(unittest.TestCase):
    def test_whatif_prints_would_register(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows-only PowerShell script test")
        powershell = shutil.which("powershell") or shutil.which("powershell.exe")
        if not powershell:
            self.skipTest("powershell not found")
        script = (
            Path(__file__).resolve().parents[2]
            / "scripts"
            / "install_windows_tasks.ps1"
        )
        self.assertTrue(script.is_file(), script)
        completed = subprocess.run(
            [powershell, "-NoProfile", "-File", str(script), "-WhatIf"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        output = (completed.stdout or "") + (completed.stderr or "")
        self.assertEqual(completed.returncode, 0, output)
        self.assertIn("Would register", output)


if __name__ == "__main__":
    unittest.main()
