"""危险 shell 命令拦截：auto 模式也强制走审批，approved 后放行。"""

from __future__ import annotations

import unittest
from unittest import mock

from tools import registry, shell_tool


class DangerousCommandDetectionTests(unittest.TestCase):
    def test_dangerous_commands_are_detected(self) -> None:
        commands = (
            r"rd /s /q C:\temp\x",
            "format D: /q",
            r"del /f /s /q C:\temp\*",
            r"Remove-Item -Recurse -Force C:\temp",
            "shutdown /s /t 0",
            "diskpart",
            "rm -rf /tmp/x",
            r"reg delete HKLM\Software\X /f",
            "bcdedit /set {default} safeboot minimal",
            r"cipher /w:C:\temp",
        )
        for command in commands:
            with self.subTest(command=command):
                reason = shell_tool.dangerous_command_reason(command)
                self.assertIsInstance(reason, str)
                self.assertTrue(reason)

    def test_normal_commands_are_not_dangerous(self) -> None:
        for command in (r"dir C:\temp", "git status"):
            with self.subTest(command=command):
                self.assertIsNone(shell_tool.dangerous_command_reason(command))

    def test_case_and_cmd_wrapper_are_handled(self) -> None:
        self.assertIsNotNone(
            shell_tool.dangerous_command_reason(r"CMD.EXE /c RD /S /Q C:\x")
        )
        self.assertIsNotNone(
            shell_tool.dangerous_command_reason(
                r'powershell -Command "remove-item -force -recurse C:\temp"'
            )
        )

    def test_echo_literals_are_not_dangerous(self) -> None:
        self.assertIsNone(shell_tool.dangerous_command_reason("echo format"))
        self.assertIsNone(
            shell_tool.dangerous_command_reason(r"cmd.exe /c echo format D:")
        )


class DangerousCommandPermissionTests(unittest.TestCase):
    def test_auto_mode_forces_confirmation_for_dangerous_command(self) -> None:
        denied = registry.check_tool_permission(
            "run_shell",
            {"command": r"rd /s /q C:\x"},
            permission_mode="auto",
        )
        self.assertIsNotNone(denied)
        assert denied is not None
        self.assertIs(denied["data"]["needs_confirmation"], True)
        self.assertEqual(denied["data"]["permission_blocked"], "dangerous_command")
        self.assertEqual(denied["data"]["permission_mode"], "auto")
        self.assertIn("dangerous_reason", denied["data"])

    def test_approved_dangerous_command_passes_in_auto(self) -> None:
        self.assertIsNone(
            registry.check_tool_permission(
                "run_shell",
                {"command": r"rd /s /q C:\x"},
                permission_mode="auto",
                approved=True,
            )
        )

    def test_auto_mode_allows_normal_command(self) -> None:
        self.assertIsNone(
            registry.check_tool_permission(
                "run_shell", {"command": "dir"}, permission_mode="auto"
            )
        )

    def test_ask_mode_behaviour_is_unchanged(self) -> None:
        self.assertIsNone(
            registry.check_tool_permission(
                "run_shell", {"command": "dir"}, permission_mode="ask"
            )
        )
        denied = registry.check_tool_permission(
            "run_shell", {"command": "python script.py"}, permission_mode="ask"
        )
        self.assertIsNotNone(denied)
        assert denied is not None
        self.assertIs(denied["data"]["needs_confirmation"], True)
        self.assertEqual(denied["data"]["permission_mode"], "ask")


class DirectHandlerFallbackTests(unittest.TestCase):
    def test_run_shell_blocks_dangerous_command_in_auto_without_approval(self) -> None:
        with mock.patch.object(
            shell_tool._config, "get_permission_mode", return_value="auto"
        ):
            result = shell_tool.run_shell(
                {"command": r"rd /s /q C:\definitely-not-executed"}
            )
        self.assertIs(result["ok"], False)
        self.assertIs(result["data"]["needs_confirmation"], True)
        self.assertEqual(result["data"]["permission_blocked"], "dangerous_command")
        self.assertEqual(result["data"]["command"], r"rd /s /q C:\definitely-not-executed")


if __name__ == "__main__":
    unittest.main()
