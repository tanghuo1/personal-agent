"""B00 red reproduction: run_shell reports a timed-out command as success.

cli/tools/shell_tool.py catches subprocess.TimeoutExpired and builds a data
envelope with ``timed_out=True`` / ``exit_code=124``, but returns it through
``ok(...)``. Callers that branch on ``ok`` therefore treat a killed command as a
successful execution and lose the strong signal that it never finished.

Expected secure behavior: a command that exceeds its timeout returns
``ok=False`` while keeping the structured timeout evidence
(``data.timed_out is True``, ``data.exit_code == 124``) and a timeout message.

Current behavior: ``ok=True``, so the strict ``ok is False`` assertion below
fails and prints the full envelope.

Run:
    .venv/Scripts/python.exe review/b00/test_shell_timeout_red.py -v
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
CLI_ROOT = REPO_ROOT / "cli"
TEMP_ROOT = Path(tempfile.mkdtemp(prefix="b00-shell-timeout-"))
# Keep every side effect out of the real repo/user data.
os.environ["DATA_DIR"] = str(TEMP_ROOT)
os.environ["AGENT_WORKSPACE"] = str(TEMP_ROOT)
os.environ["PERMISSION_MODE"] = "auto"
os.environ["SHELL_TIMEOUT"] = "1"

sys.path.insert(0, str(CLI_ROOT))

from agent import config  # noqa: E402
from tools.shell_tool import run_shell  # noqa: E402

TIMEOUT_SECONDS = 1  # config.MIN_SHELL_TIMEOUT
SLEEP_SECONDS = 5  # longer than the timeout; no side effects
TIMEOUT_EXIT_CODE = 124


def _envelope(result: dict) -> str:
    return json.dumps(result, ensure_ascii=False, indent=2)


class ShellTimeoutRedTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.temp_cwd = Path(tempfile.mkdtemp(prefix="b00-shell-cwd-"))
        cls.patch_workspace = patch.object(
            config, "workspace_root", return_value=cls.temp_cwd
        )
        cls.patch_workspace.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.patch_workspace.stop()
        shutil.rmtree(cls.temp_cwd, ignore_errors=True)
        shutil.rmtree(TEMP_ROOT, ignore_errors=True)

    def test_timeout_must_be_a_failure_with_structured_evidence(self) -> None:
        command = f'"{sys.executable}" -c "import time; time.sleep({SLEEP_SECONDS})"'
        result = run_shell({"command": command, "timeout": TIMEOUT_SECONDS})
        envelope = _envelope(result)

        self.assertIs(
            result.get("ok"),
            False,
            "A command killed by the timeout returned ok=true; callers treat it as "
            "a completed execution. Expected ok=false.\nEnvelope:\n" + envelope,
        )

        data = result.get("data") or {}
        self.assertIs(
            data.get("timed_out"),
            True,
            "Timeout evidence lost: data.timed_out must be true.\nEnvelope:\n" + envelope,
        )
        self.assertEqual(
            data.get("exit_code"),
            TIMEOUT_EXIT_CODE,
            "Timeout evidence lost: data.exit_code must be 124.\nEnvelope:\n" + envelope,
        )
        self.assertIn(
            "超时",
            result.get("message", ""),
            "Timeout message is not distinguishable.\nEnvelope:\n" + envelope,
        )

    def test_short_command_remains_successful(self) -> None:
        """Control: the ok=false assertion above is about timeouts, not all commands."""
        command = f'"{sys.executable}" -c "print(\'done\')"'
        result = run_shell({"command": command, "timeout": 5})
        envelope = _envelope(result)

        self.assertIs(result.get("ok"), True, "Normal command must stay ok=true.\n" + envelope)
        self.assertIs(
            (result.get("data") or {}).get("timed_out"),
            False,
            "Normal command must not be marked timed_out.\n" + envelope,
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
