"""R9 文件写操作权限闸门验收：``write_file`` / ``edit_file`` 受 PERMISSION_MODE 约束。

依据 ``REVIEW-L2-v1.3.md`` R9 与 ``tools/file_tools.py`` 的契约，与 ``run_shell`` 同口径：

- ``readonly``：写文件/编辑文件一律拒绝，返回 ``ok: false`` 并说明当前为只读模式；
- ``ask``（默认）：
  - 未获真实用户/UI 审批 → ``ok: false``，``data`` 为
    ``{"needs_confirmation": true, "action": ..., "path": ...}``，
    message 明确「需要用户确认后才能执行」；
  - 模型自带的 ``confirm=true`` 不授权，仍返回 needs_confirmation；
  - 内核在审批回调返回 allow 后建立 ``approved_tool_call`` 作用域才正常执行；
- ``auto``：不要求确认，直接执行。

同时验收：``list_dir`` / ``read_text_file`` 不受影响、``run_shell`` 行为不变、
注册表 schema 不再向模型暴露 ``confirm``、系统提示要求等待真实用户决定。

隔离方式：``agent.config.PROJECT_ROOT`` patch 到临时目录，真正落盘读写，
不触碰仓库文件；每个用例按需 patch ``PERMISSION_MODE``。
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import shutil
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


class PermissionCase(unittest.TestCase):
    """把项目根切到临时目录、按模式调用工具的公共装置。"""

    def setUp(self) -> None:
        self.config = require_module(self, "agent.config")
        self.file_tools = require_module(self, "tools.file_tools")
        self.file_reader = require_module(self, "tools.file_reader")

        self.root = Path(tempfile.mkdtemp(prefix="agent-w1-perm-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)

        env = patch.dict(
            os.environ,
            {"DATA_DIR": str(self.root / "data"), "NO_COLOR": "1"},
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)

        root_patch = patch.object(self.config, "PROJECT_ROOT", self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)

    def call(self, tool, params: dict, mode: str, *, approved_as: str | None = None) -> dict:
        """在指定权限模式下调用工具，并校验统一返回结构。

        ``approved_as`` 非空时模拟内核在真实用户审批后建立的作用域
        （模型参数里的 confirm 本身不产生该作用域）。
        """
        if approved_as is None:
            return self._invoke(tool, params, mode)
        from tools import registry

        with registry.approved_tool_call(approved_as):
            return self._invoke(tool, params, mode)

    def _invoke(self, tool, params: dict, mode: str) -> dict:
        with patch.dict(os.environ, {"PERMISSION_MODE": mode}):
            result = tool(params)
        self.assertIsInstance(result, dict)
        self.assertEqual(set(result), {"ok", "data", "message"})
        self.assertIs(type(result["ok"]), bool)
        self.assertIsInstance(result["data"], dict)
        self.assertIsInstance(result["message"], str)
        json.dumps(result, ensure_ascii=False)  # 结果必须可序列化
        return result

    def assert_needs_confirmation(self, result: dict, action: str, path: str) -> None:
        """ask 模式未确认时的结果契约。"""
        self.assertIs(result["ok"], False)
        self.assertEqual(
            result["data"],
            {"needs_confirmation": True, "action": action, "path": path},
        )
        self.assertIn("需要用户确认后才能执行", result["message"])

    def assert_readonly_refused(self, result: dict) -> None:
        """只读模式拒绝写操作的契约。"""
        self.assertIs(result["ok"], False)
        self.assertEqual(result["data"], {})
        self.assertIn("只读模式", result["message"])
        self.assertIn("readonly", result["message"])

    def write_text(self, relative: str, content: str) -> Path:
        """在临时项目根下写真实文件（保持换行原样）。"""
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
        return path

    def read_text(self, relative: str) -> str:
        """读取临时项目根下的文件内容。"""
        return (self.root / relative).read_text(encoding="utf-8")


class ReadonlyModeTests(PermissionCase):
    """readonly：一律拒绝，无论是否带 confirm。"""

    def test_write_file_rejected_without_confirm(self) -> None:
        """readonly × 无 confirm：拒绝且不落盘。"""
        result = self.call(
            self.file_tools.write_file, {"path": "a.txt", "content": "x"}, "readonly"
        )
        self.assert_readonly_refused(result)
        self.assertFalse((self.root / "a.txt").exists())

    def test_write_file_rejected_with_confirm(self) -> None:
        """readonly × confirm=true：仍然拒绝（只读模式不因 confirm 放行）。"""
        result = self.call(
            self.file_tools.write_file,
            {"path": "a.txt", "content": "x", "confirm": True},
            "readonly",
        )
        self.assert_readonly_refused(result)
        self.assertFalse((self.root / "a.txt").exists())

    def test_write_file_rejected_after_user_rejection(self) -> None:
        """readonly × 用户拒绝后的再次调用（confirm=false）：仍拒绝。"""
        result = self.call(
            self.file_tools.write_file,
            {"path": "a.txt", "content": "x", "confirm": False},
            "readonly",
        )
        self.assert_readonly_refused(result)
        self.assertFalse((self.root / "a.txt").exists())

    def test_edit_file_rejected_in_all_confirm_states(self) -> None:
        """readonly ×（无 confirm / confirm=true / confirm=false）：文件保持原样。"""
        target = self.write_text("a.txt", "old\n")
        for confirm in (None, True, False):
            params: dict = {"path": "a.txt", "old": "old", "new": "new"}
            if confirm is not None:
                params["confirm"] = confirm
            result = self.call(self.file_tools.edit_file, params, "readonly")
            self.assert_readonly_refused(result)
            self.assertEqual(target.read_text(encoding="utf-8"), "old\n")

    def test_read_tools_unaffected(self) -> None:
        """readonly 下 list_dir / read_text_file 正常可用。"""
        self.write_text("sub/a.txt", "hello\n")
        listed = self.call(self.file_tools.list_dir, {"path": "."}, "readonly")
        self.assertIs(listed["ok"], True)
        read = self.call(self.file_reader.read_text_file, {"path": "sub/a.txt"}, "readonly")
        self.assertIs(read["ok"], True)

    def test_run_shell_still_rejects(self) -> None:
        """run_shell 口径不变：readonly 拒绝执行命令。"""
        shell = require_module(self, "tools.shell_tool")
        result = self.call(shell.run_shell, {"command": "echo should-not-run"}, "readonly")
        self.assertIs(result["ok"], False)
        self.assertIn("只读模式", result["message"])


class AskModeTests(PermissionCase):
    """ask（默认）：未确认先返回 needs_confirmation，确认后才执行。"""

    def test_write_file_without_confirm_requests_confirmation(self) -> None:
        """ask × 无 confirm：返回 needs_confirmation，不落盘。"""
        result = self.call(
            self.file_tools.write_file, {"path": "a.txt", "content": "x"}, "ask"
        )
        self.assert_needs_confirmation(result, "write_file", "a.txt")
        self.assertFalse((self.root / "a.txt").exists())

    def test_write_file_confirm_false_requests_confirmation(self) -> None:
        """ask × confirm=false：同样视为未确认。"""
        result = self.call(
            self.file_tools.write_file,
            {"path": "a.txt", "content": "x", "confirm": False},
            "ask",
        )
        self.assert_needs_confirmation(result, "write_file", "a.txt")
        self.assertFalse((self.root / "a.txt").exists())

    def test_write_file_confirmed_executes(self) -> None:
        """ask × 真实审批作用域：正常写入（confirm 字段本身不授权）。"""
        result = self.call(
            self.file_tools.write_file,
            {"path": "a.txt", "content": "hello", "confirm": True},
            "ask",
            approved_as="write_file",
        )
        self.assertIs(result["ok"], True)
        self.assertEqual(self.read_text("a.txt"), "hello")

    def test_write_file_confirm_alone_is_not_authorization(self) -> None:
        """ask × 仅模型自带 confirm=true：仍返回 needs_confirmation，不落盘。"""
        result = self.call(
            self.file_tools.write_file,
            {"path": "a.txt", "content": "hello", "confirm": True},
            "ask",
        )
        self.assert_needs_confirmation(result, "write_file", "a.txt")
        self.assertFalse((self.root / "a.txt").exists())

    def test_write_file_retry_after_user_rejection(self) -> None:
        """ask × 用户拒绝后模型再次调用：仍未执行；真实审批后才落盘。"""
        for _ in range(2):
            result = self.call(
                self.file_tools.write_file, {"path": "a.txt", "content": "x"}, "ask"
            )
            self.assert_needs_confirmation(result, "write_file", "a.txt")
        self.assertFalse((self.root / "a.txt").exists())

        # 用户随后明确同意：内核建立审批作用域后才落盘。
        approved = self.call(
            self.file_tools.write_file,
            {"path": "a.txt", "content": "x", "confirm": True},
            "ask",
            approved_as="write_file",
        )
        self.assertIs(approved["ok"], True)
        self.assertEqual(self.read_text("a.txt"), "x")

    def test_edit_file_without_confirm_requests_confirmation(self) -> None:
        """ask × 无 confirm：edit_file 返回 needs_confirmation，文件不变。"""
        target = self.write_text("a.txt", "old\n")
        result = self.call(
            self.file_tools.edit_file,
            {"path": "a.txt", "old": "old", "new": "new"},
            "ask",
        )
        self.assert_needs_confirmation(result, "edit_file", "a.txt")
        self.assertEqual(target.read_text(encoding="utf-8"), "old\n")

    def test_edit_file_confirmed_executes(self) -> None:
        """ask × 真实审批作用域：正常替换。"""
        self.write_text("a.txt", "old\n")
        result = self.call(
            self.file_tools.edit_file,
            {"path": "a.txt", "old": "old", "new": "new", "confirm": True},
            "ask",
            approved_as="edit_file",
        )
        self.assertIs(result["ok"], True)
        self.assertEqual(self.read_text("a.txt"), "new\n")

    def test_edit_file_retry_after_user_rejection(self) -> None:
        """ask × 用户拒绝后的再次调用：仍返回 needs_confirmation，内容不变。"""
        target = self.write_text("a.txt", "old\n")
        for _ in range(2):
            result = self.call(
                self.file_tools.edit_file,
                {"path": "a.txt", "old": "old", "new": "new", "confirm": False},
                "ask",
            )
            self.assert_needs_confirmation(result, "edit_file", "a.txt")
        self.assertEqual(target.read_text(encoding="utf-8"), "old\n")

    def test_non_boolean_confirm_does_not_authorize(self) -> None:
        """confirm 非布尔值也不会被当作已确认：仍返回 needs_confirmation。"""
        result = self.call(
            self.file_tools.write_file,
            {"path": "a.txt", "content": "x", "confirm": "yes"},
            "ask",
        )
        self.assertIs(result["ok"], False)
        self.assertIs(result["data"].get("needs_confirmation"), True)
        self.assertFalse((self.root / "a.txt").exists())

    def test_read_tools_do_not_need_confirmation(self) -> None:
        """ask 下只读工具不受闸门影响。"""
        self.write_text("a.txt", "hello\n")
        listed = self.call(self.file_tools.list_dir, {"path": "."}, "ask")
        self.assertIs(listed["ok"], True)
        read = self.call(self.file_reader.read_text_file, {"path": "a.txt"}, "ask")
        self.assertIs(read["ok"], True)


class AutoModeTests(PermissionCase):
    """auto：不要求 confirm，直接执行。"""

    def test_write_file_without_confirm_executes(self) -> None:
        """auto × 无 confirm：直接写入。"""
        result = self.call(
            self.file_tools.write_file, {"path": "a.txt", "content": "x"}, "auto"
        )
        self.assertIs(result["ok"], True)
        self.assertEqual(self.read_text("a.txt"), "x")

    def test_write_file_with_confirm_executes(self) -> None:
        """auto × confirm=true：照常执行（confirm 被忽略）。"""
        result = self.call(
            self.file_tools.write_file,
            {"path": "a.txt", "content": "x", "confirm": True},
            "auto",
        )
        self.assertIs(result["ok"], True)
        self.assertEqual(self.read_text("a.txt"), "x")

    def test_edit_file_without_confirm_executes(self) -> None:
        """auto × 无 confirm：直接替换。"""
        self.write_text("a.txt", "old\n")
        result = self.call(
            self.file_tools.edit_file,
            {"path": "a.txt", "old": "old", "new": "new"},
            "auto",
        )
        self.assertIs(result["ok"], True)
        self.assertEqual(self.read_text("a.txt"), "new\n")

    def test_edit_file_retry_confirm_false_executes(self) -> None:
        """auto × confirm=false：不生效为闸门，照常执行。"""
        self.write_text("a.txt", "old\n")
        result = self.call(
            self.file_tools.edit_file,
            {"path": "a.txt", "old": "old", "new": "new", "confirm": False},
            "auto",
        )
        self.assertIs(result["ok"], True)
        self.assertEqual(self.read_text("a.txt"), "new\n")


class SchemaAndPromptTests(unittest.TestCase):
    """注册表 schema 与系统提示：confirm 不再暴露给模型，审批来自真实用户。"""

    def test_confirm_parameter_is_not_model_visible(self) -> None:
        """get_tool_schemas() 中写工具不再带 confirm（模型无法自我授权）。"""
        registry = require_module(self, "tools.registry")
        schemas = {
            item["function"]["name"]: item["function"]
            for item in registry.get_tool_schemas()
        }
        for name in ("write_file", "edit_file", "run_shell", "run_in_background"):
            with self.subTest(tool=name):
                self.assertIn(name, schemas)
                properties = schemas[name]["parameters"].get("properties", {})
                self.assertNotIn("confirm", properties)

    def test_registry_schema_rejects_model_supplied_confirm(self) -> None:
        """分发前校验：模型自带的 confirm 是额外参数，直接拒绝。"""
        registry = require_module(self, "tools.registry")
        errors = registry.validate_params(
            "write_file", {"path": "a.txt", "content": "x", "confirm": True}
        )
        self.assertTrue(errors)
        self.assertTrue(any("confirm" in error for error in errors), errors)

    def test_system_prompt_mentions_user_approval(self) -> None:
        """系统提示要求等待真实用户决定，而不是让模型补 confirm。"""
        graph = require_module(self, "agent.graph")
        prompt = graph._build_system_prompt({}, [], [])
        self.assertIn("needs_confirmation", prompt)
        self.assertIn("不要自行", prompt)
        self.assertIn("readonly", prompt)
        self.assertNotIn("confirm=true", prompt)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
