"""B03：受控 shell 的失败/超时必须是失败，但结构化证据不能丢。

覆盖：
- 超时：``ok=False``，``data`` 保留 exit_code=124、stdout/stderr、timed_out、
  duration_ms、cwd、error_code="timeout"、retryable=True、side_effect_state="unknown"；
- 非 0 退出：``ok=False``，``data`` 保留真实 exit_code 与 stdout/stderr、
  error_code="nonzero_exit"、retryable=False、side_effect_state="unknown"；
- 正常退出语义不变，并补上默认的 error_code/retryable/side_effect_state。
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent import config
from tools.shell_tool import TIMEOUT_EXIT_CODE, run_shell

TIMEOUT_SECONDS = 1
SLEEP_SECONDS = 5


class ShellFailureEnvelopeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.workspace = Path(tempfile.mkdtemp(prefix="b03-shell-cwd-"))
        cls.patch_workspace = patch.object(
            config, "workspace_root", return_value=cls.workspace
        )
        cls.patch_workspace.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.patch_workspace.stop()
        shutil.rmtree(cls.workspace, ignore_errors=True)

    def _run(self, params: dict) -> dict:
        with patch.dict(os.environ, {"PERMISSION_MODE": "auto"}):
            return run_shell(params)

    def test_timeout_is_failure_with_structured_evidence(self) -> None:
        command = (
            f'"{sys.executable}" -c "import time; time.sleep({SLEEP_SECONDS})"'
        )
        result = self._run({"command": command, "timeout": TIMEOUT_SECONDS})

        self.assertIs(result["ok"], False, "超时不能返回 ok=true")
        data = result["data"]
        self.assertEqual(data["command"], command)
        self.assertEqual(data["exit_code"], TIMEOUT_EXIT_CODE)
        self.assertIs(data["timed_out"], True)
        self.assertEqual(data["error_code"], "timeout")
        self.assertIs(data["retryable"], True)
        self.assertEqual(data["side_effect_state"], "unknown")
        self.assertIsInstance(data["stdout"], str)
        self.assertIsInstance(data["stderr"], str)
        self.assertIsInstance(data["truncated"], bool)
        self.assertIsInstance(data["duration_ms"], int)
        self.assertEqual(Path(data["cwd"]).resolve(), self.workspace.resolve())
        self.assertIn("超时", result["message"])

    def test_nonzero_exit_is_failure_with_structured_evidence(self) -> None:
        command = (
            f'"{sys.executable}" -c "import sys; print(\'out\'); '
            'sys.stderr.write(\'boom\'); sys.exit(3)"'
        )
        result = self._run({"command": command, "timeout": 5})

        self.assertIs(result["ok"], False, "非 0 退出不能返回 ok=true")
        data = result["data"]
        self.assertEqual(data["command"], command)
        self.assertEqual(data["exit_code"], 3)
        self.assertIs(data["timed_out"], False)
        self.assertIn("out", data["stdout"])
        self.assertIn("boom", data["stderr"])
        self.assertIs(data["truncated"], False)
        self.assertEqual(data["error_code"], "nonzero_exit")
        self.assertIs(data["retryable"], False)
        self.assertEqual(data["side_effect_state"], "unknown")
        self.assertIsInstance(data["duration_ms"], int)
        self.assertEqual(Path(data["cwd"]).resolve(), self.workspace.resolve())
        self.assertIn("退出码 3", result["message"])

    def test_success_keeps_compatible_envelope(self) -> None:
        command = f'"{sys.executable}" -c "print(\'done\')"'
        result = self._run({"command": command, "timeout": 5})

        self.assertIs(result["ok"], True)
        data = result["data"]
        self.assertEqual(data["exit_code"], 0)
        self.assertIs(data["timed_out"], False)
        self.assertEqual(data["error_code"], "")
        self.assertIs(data["retryable"], False)
        self.assertEqual(data["side_effect_state"], "none")

    def test_failure_data_is_not_hidden_behind_message(self) -> None:
        result = self._run(
            {
                "command": f'"{sys.executable}" -c "import sys; sys.exit(7)"',
                "timeout": 5,
            }
        )
        self.assertIs(result["ok"], False)
        self.assertIsInstance(result["data"], dict)
        self.assertTrue(result["data"], "失败时 data 不应为空")


if __name__ == "__main__":
    unittest.main(verbosity=2)
