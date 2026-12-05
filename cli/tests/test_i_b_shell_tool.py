"""I-B 受控 shell 验收：``run_shell`` 的权限分级、白名单与输出截断。

依据 ``MASTER-PLAN-2026-12-01.md`` P0 #5 与 ``tools/shell_tool.py`` 的契约：
- ``readonly``：任何命令都拒绝，只给可读提示；
- ``ask``（默认）：仅放行只读白名单（含 ``git status`` / ``echo`` 等），
  非白名单命令与含元字符的命令一律拒绝，且**不执行**；
- ``auto``：放行任意命令；
- 输出超过 ``SHELL_MAX_OUTPUT_CHARS`` 时截断并标注，``truncated`` 为 True；
- 任何失败都返回 ``{"ok": False, "data": <结构化证据或 {}>, "message": <可读中文>}``，
  不抛栈；超时与非 0 退出保留 exit_code/stdout/stderr 等证据。

命令选择：只跑 ``echo`` / ``git status`` / ``sys.executable --version`` 这类
无副作用命令，绝不执行删除、安装或网络写操作。
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


def require_module(test_case: unittest.TestCase, name: str):
    """并行实现未合入时跳过依赖该模块的契约测试。"""
    try:
        available = importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        available = False
    if not available:
        test_case.skipTest(f"{name} 尚未合并")
    return importlib.import_module(name)


class ShellToolCase(unittest.TestCase):
    def setUp(self) -> None:
        self.config = require_module(self, "agent.config")
        self.shell = require_module(self, "tools.shell_tool")

        self.root = Path(tempfile.mkdtemp(prefix="agent-i-b-shell-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)

        # 项目根指向临时目录：git 等命令就在空目录里跑，不影响仓库。
        root_patch = patch.object(self.config, "PROJECT_ROOT", self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)

        env = patch.dict(
            os.environ,
            {"DATA_DIR": str(self.root / "data"), "NO_COLOR": "1"},
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

    def run_in_mode(self, mode: str, params: dict, **env: str) -> dict:
        """在指定权限模式下调用 ``run_shell``。"""
        overrides = {"PERMISSION_MODE": mode, **env}
        with patch.dict(os.environ, overrides):
            result = self.shell.run_shell(params)
        self.assertIsInstance(result, dict)
        self.assertEqual(set(result), {"ok", "data", "message"})
        self.assertIs(type(result["ok"]), bool)
        self.assertIsInstance(result["data"], dict)
        self.assertIsInstance(result["message"], str)
        json.dumps(result, ensure_ascii=False)  # 结果必须可序列化
        return result


class ReadonlyModeTests(ShellToolCase):
    def test_readonly_rejects_every_command(self) -> None:
        """P0 #5：只读模式下即便白名单内的命令也拒绝，并提示切换模式。"""
        result = self.run_in_mode("readonly", {"command": "echo should-not-run"})

        self.assertIs(result["ok"], False)
        self.assertIn("只读模式", result["message"])
        self.assertIn("readonly", result["message"])
        self.assertIn("ask", result["message"])
        self.assertEqual(result["data"], {}, "拒绝执行时不应带执行结果")


class AskModeTests(ShellToolCase):
    def test_ask_allows_whitelisted_echo(self) -> None:
        """P0 #5：ask 模式放行白名单内的 ``echo``，并返回真实输出。"""
        result = self.run_in_mode("ask", {"command": "echo agent-i-b-shell"})

        self.assertIs(result["ok"], True, f"白名单命令被拒绝：{result['message']!r}")
        self.assertIn("agent-i-b-shell", result["data"]["stdout"])
        self.assertEqual(result["data"]["exit_code"], 0)
        self.assertIs(result["data"]["timed_out"], False)
        self.assertIs(result["data"]["truncated"], False)
        self.assertEqual(result["data"]["command"], "echo agent-i-b-shell")

    def test_ask_allows_readonly_git_status(self) -> None:
        """P0 #5：``git status`` 属于只读白名单（不被权限层拦截）。

        临时根目录不是 git 仓库，命令本身可能以非 0 退出；这里只断言
        权限层放行了它（未被白名单拒绝且进程真的启动）。
        """
        result = self.run_in_mode("ask", {"command": "git status"})

        self.assertNotIn("白名单", result["message"], "git status 被权限层拦下了")
        self.assertIn("命令执行完成", result["message"], "git status 未真正执行")
        if result["ok"]:
            self.assertEqual(result["data"]["exit_code"], 0)
            self.assertEqual(result["data"]["command"], "git status")
        else:
            # 非 0 退出仍是失败，但结构化证据（真实退出码）不能丢。
            self.assertNotEqual(result["data"]["exit_code"], 0)
            self.assertIs(result["data"]["timed_out"], False)
            self.assertEqual(result["data"]["error_code"], "nonzero_exit")
            self.assertEqual(result["data"]["command"], "git status")
            self.assertIn("退出码", result["message"])

    def test_ask_rejects_non_whitelisted_command(self) -> None:
        """P0 #5：非白名单命令被拒绝，提示补充 ``auto`` 模式，且未执行。"""
        interpreter = str(Path(sys.executable))
        result = self.run_in_mode(
            "ask", {"command": f'"{interpreter}" -c "print(42)"'}
        )

        self.assertIs(result["ok"], False, "非白名单命令竟然执行成功")
        self.assertIn("白名单", result["message"])
        self.assertIn("ask", result["message"])
        self.assertEqual(result["data"], {})
        self.assertNotIn("42", json.dumps(result["data"]), "拒绝时不应有执行输出")

    def test_ask_rejects_shell_metacharacters(self) -> None:
        """P0 #5：含重定向/管道等元字符的命令在 ask 模式一律拒绝。"""
        for command in ("echo hi > hijack.txt", "echo hi | more", "echo a && echo b"):
            with self.subTest(command=command):
                result = self.run_in_mode("ask", {"command": command})
                self.assertIs(result["ok"], False)
                self.assertIn("白名单", result["message"])

        self.assertFalse(
            (Path.cwd() / "hijack.txt").exists(), "被拒绝的重定向竟然写入了文件"
        )

    def test_ask_truncates_long_output_with_marker(self) -> None:
        """P0 #5：输出超过 SHELL_MAX_OUTPUT_CHARS 时截断并标注。"""
        long_text = "x" * 200

        result = self.run_in_mode(
            "ask", {"command": f"echo {long_text}"}, SHELL_MAX_OUTPUT_CHARS="30"
        )

        self.assertIs(result["ok"], True)
        self.assertIs(result["data"]["truncated"], True, "超长输出未标记 truncated")
        self.assertIn("[输出已截断", result["data"]["stdout"])
        self.assertLess(len(result["data"]["stdout"]), len(long_text))
        self.assertIn("截断", result["message"])


class AutoModeTests(ShellToolCase):
    def test_auto_allows_commands_outside_the_whitelist(self) -> None:
        """P0 #5：auto 模式放行 ask 模式会拒绝的命令。"""
        interpreter = str(Path(sys.executable))

        result = self.run_in_mode(
            "auto", {"command": f'"{interpreter}" -c "print(42)"'}
        )

        self.assertIs(result["ok"], True, f"auto 模式仍拒绝命令：{result['message']!r}")
        self.assertIn("42", result["data"]["stdout"])
        self.assertEqual(result["data"]["exit_code"], 0)

    def test_custom_timeout_is_respected_and_reported(self) -> None:
        """P0 #5：显式 timeout 生效，结果里保留命令与耗时字段。"""
        result = self.run_in_mode("auto", {"command": "echo timeout-ok", "timeout": 5})

        self.assertIs(result["ok"], True)
        self.assertIsInstance(result["data"]["duration_ms"], int)
        self.assertIs(result["data"]["timed_out"], False)
        self.assertEqual(
            Path(result["data"]["cwd"]).resolve(),
            Path(self.root).resolve(),
            "cwd 应为项目根",
        )


class InvalidInputTests(ShellToolCase):
    def test_invalid_params_fail_readably(self) -> None:
        """P0 #5：参数非法时返回可读失败，不抛异常。"""
        cases = [
            ("非 dict", "params 必须是 dict 类型"),
            ({}, "command 必须是非空字符串"),
            ({"command": "   "}, "command 必须是非空字符串"),
            ({"command": "echo x", "timeout": "soon"}, "timeout 必须是数字"),
        ]
        for params, expected in cases:
            with self.subTest(params=params):
                result = self.run_in_mode("auto", params)
                self.assertIs(result["ok"], False)
                self.assertIn(expected, result["message"])

    def test_missing_binary_fails_readably(self) -> None:
        """P0 #5：命令不存在时转可读提示（auto 模式下才会真的去启动进程）。"""
        result = self.run_in_mode("auto", {"command": "agent-i-b-no-such-command"})

        self.assertIs(result["ok"], False)
        self.assertIn("未找到命令", result["message"])
        self.assertNotIn("Traceback", result["message"])


if __name__ == "__main__":
    unittest.main()
