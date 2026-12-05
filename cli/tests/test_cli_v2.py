"""CLI v2 交互契约验收（规格 3.2、3.3、3.5）。"""

from __future__ import annotations

import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


def require_modules(test_case: unittest.TestCase, *names: str) -> None:
    """CLI 并行实现未合入时跳过相应契约测试。"""
    try:
        missing = [name for name in names if importlib.util.find_spec(name) is None]
    except ModuleNotFoundError:
        missing = list(names)
    if missing:
        test_case.skipTest(f"CLI 实现尚未合并：{', '.join(missing)}")


class CommandParsingTests(unittest.TestCase):
    def setUp(self) -> None:
        require_modules(self, "cli.commands")

    def test_command_names_are_case_insensitive_and_arguments_trimmed(self) -> None:
        """覆盖规格 3.3：命令名小写匹配，参数去除首尾空白。"""
        from cli.commands import parse_command

        self.assertEqual(parse_command("/MoDeL   local-model  "), ("model", "local-model"))
        self.assertEqual(parse_command("/MODELS"), ("models", ""))

    def test_unknown_command_shows_help_hint(self) -> None:
        """覆盖规格 3.3：未知命令给出可读的 /help 提示。"""
        from cli.commands import dispatch_command

        response = dispatch_command("/not-a-real-command")
        self.assertIsInstance(response, str)
        self.assertIn("未识别的命令", response)
        self.assertIn("/help", response)


class CliRunTests(unittest.TestCase):
    def setUp(self) -> None:
        require_modules(self, "cli.app")

    def test_one_shot_mode_returns_reply_and_zero(self) -> None:
        """覆盖规格 3.1.2：一次性参数传入内核、输出回复并成功退出。"""
        import main
        from cli import app as cli_app

        with patch.dict(
            os.environ,
            {"MAGPIE_BASE_URL": "http://127.0.0.1:3425/v1", "DEFAULT_MODEL": "test-model"},
        ), patch.object(sys, "argv", ["personal-agent", "你好 CLI"]), patch(
            "cli.app.run_agent", return_value="你好，已处理。"
        ) as run_agent, patch("builtins.input", side_effect=AssertionError("一次性模式不应进入 REPL")):
            with patch("builtins.print") as print_output:
                exit_code = main.main()

        args, kwargs = run_agent.call_args
        self.assertEqual(args, ("你好 CLI",))
        self.assertIs(
            kwargs.get("approval_handler"),
            cli_app._terminal_approval_handler,
            "一次性模式也必须携带真实终端审批回调",
        )
        self.assertEqual(exit_code, 0)
        self.assertTrue(any("你好，已处理。" in str(call) for call in print_output.call_args_list))

    def test_one_shot_failure_returns_one_with_readable_error(self) -> None:
        """覆盖规格 3.1.2：单次处理失败返回退出码 1 和可读错误。"""
        import main

        with patch.dict(
            os.environ,
            {"MAGPIE_BASE_URL": "http://127.0.0.1:3425/v1", "DEFAULT_MODEL": "test-model"},
        ), patch.object(sys, "argv", ["personal-agent", "会失败的输入"]), patch(
            "cli.app.run_agent", side_effect=RuntimeError("注入的 CLI 失败")
        ), patch("builtins.print") as print_output:
            exit_code = main.main()

        self.assertEqual(exit_code, 1)
        output = " ".join(str(call) for call in print_output.call_args_list)
        self.assertIn("失败", output)


class StatusBarTests(unittest.TestCase):
    def setUp(self) -> None:
        require_modules(self, "cli.render")

    def test_status_bar_contains_fields_in_spec_order(self) -> None:
        """覆盖规格 3.2：状态栏按助理名、模型、目录、待办数显示。"""
        from cli.render import render_status_bar

        rendered = render_status_bar(
            model="test-model", cwd="C:/project", pending_todos=4
        )
        expected_fields = ("私人助理", "test-model", "C:/project", "4")
        positions = [rendered.index(field) for field in expected_fields]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("模型", rendered)
        self.assertIn("目录", rendered)
        self.assertIn("待办", rendered)

    def test_no_color_disables_ansi_escape_sequences(self) -> None:
        """覆盖规格 3.5：NO_COLOR=1 关闭状态栏全部 ANSI 颜色。"""
        from cli.render import render_status_bar

        with patch.dict(os.environ, {"NO_COLOR": "1"}):
            rendered = render_status_bar(
                model="test-model", cwd="/tmp/project", pending_todos=2
            )
        self.assertNotIn("\x1b[", rendered)


if __name__ == "__main__":
    unittest.main()
