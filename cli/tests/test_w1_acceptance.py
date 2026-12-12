"""W1-D 验收：写文件工具的权限闸门（readonly / ask / auto）。

依据 W1 契约（REVIEW-L2-v1.3.md P2-1 与 ``MASTER-PLAN-2026-12-01.md`` #12）：

- ``PERMISSION_MODE=readonly``：``write_file`` / ``edit_file`` 一律 ``ok: false``，
  文件不得被创建或修改；
- ``ask``（默认）：未获真实用户审批时 ``ok: false`` 且
  ``data["needs_confirmation"] is True``，文件不动；内核在审批回调返回 allow 后
  建立 ``approved_tool_call`` 作用域才正常写入/替换；
- ``auto``：无需确认，直接成功；
- 注册表 schema：``write_file`` / ``edit_file`` 不再暴露 ``confirm`` 参数，
  模型自带的 ``confirm`` 会被当作额外参数拒绝，不能自我授权；
- 系统提示里要有「确认」相关规则（模型知道等待真实用户决定）。

隔离要求：``PROJECT_ROOT`` 指向临时目录（写文件落在临时目录，不碰仓库）、
``DATA_DIR`` / ``APPDATA`` 一律临时目录，不联网、不起子进程。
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
from typing import Any
from unittest.mock import patch

WRITE_TOOLS = ("write_file", "edit_file")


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
    """临时项目根 + 临时数据目录；按权限模式调用注册表里的写文件工具。"""

    def setUp(self) -> None:
        self.config = require_module(self, "agent.config")
        self.registry = require_module(self, "tools.registry")
        self.file_tools = require_module(self, "tools.file_tools")

        self.root = Path(tempfile.mkdtemp(prefix="agent-w1-perm-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        self.data_dir = self.root / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)

        # 项目根 = 临时目录：写入工具的安全根与技能目录都落在这里。
        root_patch = patch.object(self.config, "PROJECT_ROOT", self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)

        env_patch = patch.dict(
            os.environ,
            {
                "DATA_DIR": str(self.data_dir),
                "APPDATA": str(self.data_dir / "appdata"),
                "NO_COLOR": "1",
            },
            clear=False,
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

    # -- 调用工具（走注册表的 schema 校验 + handler，等价于内核分发） --------
    def call_tool(
        self,
        name: str,
        params: dict[str, Any],
        mode: str | None,
        *,
        approved_as: str | None = None,
    ) -> dict:
        """按指定权限模式调用工具，并校验统一返回结构。

        参数：name 为工具名，params 为入参，mode 为 ``PERMISSION_MODE``
        （``None`` 表示从环境中移除该变量，走默认值）。
        ``approved_as`` 非空时模拟真实用户审批后内核建立的作用域；
        ``confirm`` 是内部旧字段，不属于模型可见 schema，校验时忽略。
        返回：工具的返回字典（``{"ok", "data", "message"}``）。
        """
        handler = self.registry.get_handler(name)
        self.assertTrue(callable(handler), f"注册表里没有工具 {name}")

        environment = {"PERMISSION_MODE": mode} if mode is not None else {}
        schema_params = {
            key: value for key, value in params.items() if key != "confirm"
        }

        def invoke() -> dict:
            with patch.dict(os.environ, environment, clear=False):
                if mode is None:
                    os.environ.pop("PERMISSION_MODE", None)
                self.assertEqual(
                    self.registry.validate_params(name, schema_params),
                    [],
                    "入参未通过 schema 校验",
                )
                return handler(params)

        if approved_as is None:
            result = invoke()
        else:
            with self.registry.approved_tool_call(approved_as):
                result = invoke()

        self.assertIsInstance(result, dict)
        self.assertEqual(set(result), {"ok", "data", "message"}, f"{name} 返回结构不符合约定")
        self.assertIs(type(result["ok"]), bool)
        self.assertIsInstance(result["data"], dict)
        self.assertIsInstance(result["message"], str)
        # 结果要能原样进上下文（JSON 序列化）
        json.dumps(result, ensure_ascii=False)
        return result

    def write_file(self, params: dict[str, Any], mode: str | None) -> dict:
        return self.call_tool("write_file", params, mode)

    def edit_file(self, params: dict[str, Any], mode: str | None) -> dict:
        return self.call_tool("edit_file", params, mode)

    # -- 断言辅助 ---------------------------------------------------------
    def assert_rejected(self, result: dict) -> None:
        """断言工具被拒绝：ok 为 False 且没有产生 data 里的成功字段。"""
        self.assertIs(result["ok"], False, f"应拒绝却成功了：{result}")
        self.assertTrue(result["message"].strip(), "拒绝时必须给出可读原因")

    def assert_needs_confirmation(self, result: dict) -> None:
        """断言是「需要用户确认」的拒绝（而不是路径/参数错误）。"""
        self.assert_rejected(result)
        self.assertIs(
            result["data"].get("needs_confirmation"),
            True,
            f"ask 模式应标记 data['needs_confirmation'] is True：{result}",
        )

    def seed_file(self, relative: str, text: str) -> Path:
        """直接在临时项目根里造一个文件（不经过被测工具）。"""
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def read(self, relative: str) -> str:
        return (self.root / relative).read_text(encoding="utf-8")


class ReadonlyModeTests(PermissionCase):
    """``PERMISSION_MODE=readonly``：写与编辑一律拒绝，文件不动。"""

    def test_write_file_rejected_in_readonly(self) -> None:
        """只读模式拒绝新建文件，且不留下任何文件。"""
        result = self.write_file({"path": "readonly.txt", "content": "不许写"}, "readonly")

        self.assert_rejected(result)
        self.assertTrue(
            "只读" in result["message"] or "readonly" in result["message"],
            f"拒绝原因应说明只读模式：{result['message']!r}",
        )
        self.assertFalse((self.root / "readonly.txt").exists(), "只读模式下文件被创建了")

    def test_edit_file_rejected_in_readonly(self) -> None:
        """只读模式拒绝编辑已存在的文件，内容保持原样。"""
        self.seed_file("keep.txt", "原始内容\n")

        result = self.edit_file(
            {"path": "keep.txt", "old": "原始内容", "new": "被改掉"}, "readonly"
        )

        self.assert_rejected(result)
        self.assertTrue(
            "只读" in result["message"] or "readonly" in result["message"],
            f"拒绝原因应说明只读模式：{result['message']!r}",
        )
        self.assertEqual(self.read("keep.txt"), "原始内容\n", "只读模式下文件被改动了")

    def test_readonly_is_not_bypassed_by_confirm(self) -> None:
        """只读是硬闸门：即便调用方传了 confirm=true 也照样拒绝。"""
        result = self.write_file(
            {"path": "readonly-confirm.txt", "content": "x", "confirm": True}, "readonly"
        )

        self.assert_rejected(result)
        self.assertFalse((self.root / "readonly-confirm.txt").exists())


class AskModeTests(PermissionCase):
    """``ask``：先问用户。未确认 → 拒绝并标记 needs_confirmation；确认后正常执行。"""

    def test_write_without_confirm_needs_confirmation(self) -> None:
        """ask 模式缺 confirm：ok 为 False，data 标记需要确认，文件不创建。"""
        result = self.write_file({"path": "ask.txt", "content": "你好"}, "ask")

        self.assert_needs_confirmation(result)
        self.assertFalse((self.root / "ask.txt").exists(), "未确认前不应写文件")

    def test_write_with_confirm_succeeds(self) -> None:
        """ask 模式 + 真实审批作用域：真正写进临时目录并返回路径与字节数。"""
        result = self.call_tool(
            "write_file",
            {"path": "ask-ok.txt", "content": "已确认写入", "confirm": True},
            "ask",
            approved_as="write_file",
        )

        self.assertIs(result["ok"], True, f"确认后应成功：{result}")
        self.assertTrue((self.root / "ask-ok.txt").exists(), "确认后文件没有落盘")
        self.assertEqual(self.read("ask-ok.txt"), "已确认写入")
        self.assertIn("ask-ok.txt", result["data"].get("path", ""))
        self.assertIs(result["data"].get("needs_confirmation", False), False)

    def test_write_with_model_confirm_only_is_rejected(self) -> None:
        """ask 模式仅模型自带 confirm=true：没有审批作用域，仍要求确认。"""
        result = self.write_file(
            {"path": "ask-model.txt", "content": "x", "confirm": True}, "ask"
        )

        self.assert_needs_confirmation(result)
        self.assertFalse((self.root / "ask-model.txt").exists())

    def test_edit_without_confirm_needs_confirmation(self) -> None:
        """ask 模式缺 confirm 的编辑被拦下，文件内容不变。"""
        self.seed_file("edit-ask.txt", "旧内容\n")

        result = self.edit_file(
            {"path": "edit-ask.txt", "old": "旧内容", "new": "新内容"}, "ask"
        )

        self.assert_needs_confirmation(result)
        self.assertEqual(self.read("edit-ask.txt"), "旧内容\n", "未确认前文件被改动了")

    def test_edit_with_confirm_succeeds(self) -> None:
        """ask 模式 + 真实审批作用域：编辑真正生效。"""
        self.seed_file("edit-ok.txt", "旧内容\n")

        result = self.call_tool(
            "edit_file",
            {"path": "edit-ok.txt", "old": "旧内容", "new": "新内容", "confirm": True},
            "ask",
            approved_as="edit_file",
        )

        self.assertIs(result["ok"], True, f"确认后应成功：{result}")
        self.assertEqual(self.read("edit-ok.txt"), "新内容\n")

    def test_confirm_false_behaves_like_missing(self) -> None:
        """显式 confirm=false 与省略等价：仍然要求确认。"""
        result = self.write_file(
            {"path": "ask-false.txt", "content": "x", "confirm": False}, "ask"
        )

        self.assert_needs_confirmation(result)
        self.assertFalse((self.root / "ask-false.txt").exists())

    def test_default_mode_is_ask(self) -> None:
        """未设置 PERMISSION_MODE 时按默认 ask 处理：需要确认。"""
        result = self.write_file({"path": "default.txt", "content": "x"}, None)

        self.assert_needs_confirmation(result)
        self.assertFalse((self.root / "default.txt").exists())


class AutoModeTests(PermissionCase):
    """``auto``：不需要确认，直接执行。"""

    def test_write_succeeds_without_confirm(self) -> None:
        """auto 模式写入直接成功（临时目录）。"""
        result = self.write_file({"path": "auto/auto.txt", "content": "直接写"}, "auto")

        self.assertIs(result["ok"], True, f"auto 模式应直接成功：{result}")
        self.assertEqual(self.read("auto/auto.txt"), "直接写")
        reported = Path(result["data"].get("path", ""))
        self.assertTrue(reported.is_absolute(), f"应返回绝对路径：{reported}")
        self.assertTrue(
            reported.as_posix().endswith("auto/auto.txt"),
            f"绝对路径应以 auto/auto.txt 结尾：{reported}",
        )
        self.assertTrue(reported.is_file(), "返回的绝对路径应指向真实写入的文件")
        self.assertEqual(result["data"].get("relativePath"), "auto/auto.txt")

    def test_edit_succeeds_without_confirm(self) -> None:
        """auto 模式编辑直接成功。"""
        self.seed_file("auto-edit.txt", "旧\n")

        result = self.edit_file(
            {"path": "auto-edit.txt", "old": "旧", "new": "新"}, "auto"
        )

        self.assertIs(result["ok"], True, f"auto 模式应直接成功：{result}")
        self.assertEqual(self.read("auto-edit.txt"), "新\n")


class ConfirmSchemaTests(PermissionCase):
    """注册表 schema：``confirm`` 不再暴露给模型，不能作为授权参数。"""

    def test_confirm_is_not_declared(self) -> None:
        """两个写工具的 parameters 里都不再有 confirm。"""
        for name in WRITE_TOOLS:
            with self.subTest(tool=name):
                spec = self.registry.TOOL_REGISTRY.get(name)
                self.assertIsNotNone(spec, f"注册表缺少工具 {name}")
                properties = spec.parameters.get("properties") or {}
                self.assertNotIn("confirm", properties)
                self.assertNotIn("confirm", spec.parameters.get("required") or [])

    def test_confirm_is_not_visible_in_tool_schemas(self) -> None:
        """下发给模型的 tools 里也看不到 confirm（模型无法自我授权）。"""
        schemas = {
            item["function"]["name"]: item["function"] for item in self.registry.get_tool_schemas()
        }
        for name in WRITE_TOOLS:
            with self.subTest(tool=name):
                self.assertIn(name, schemas, f"模型可见工具里缺少 {name}")
                self.assertNotIn(
                    "confirm", schemas[name]["parameters"].get("properties", {})
                )

    def test_confirm_is_rejected_as_extra_parameter(self) -> None:
        """模型自带的 confirm（无论布尔与否）都被 schema 校验拦下。"""
        for name, params in (
            ("write_file", {"path": "x.txt", "content": "x", "confirm": "yes"}),
            ("edit_file", {"path": "x.txt", "old": "a", "new": "b", "confirm": 1}),
            ("write_file", {"path": "x.txt", "content": "x", "confirm": True}),
        ):
            with self.subTest(tool=name, confirm=params["confirm"]):
                errors = self.registry.validate_params(name, params)
                self.assertTrue(errors, f"{name} 应拒绝额外 confirm")
                self.assertTrue(
                    any("confirm" in error for error in errors),
                    f"{name} 错误信息未指明 confirm：{errors}",
                )


class SystemPromptConfirmationTests(PermissionCase):
    """系统提示里要有确认规则，模型才知道 ask 模式先问用户。"""

    def test_system_prompt_mentions_confirmation(self) -> None:
        """系统提示含「确认」规则。"""
        graph = require_module(self, "agent.graph")

        prompt = graph._build_system_prompt({}, [], [])

        self.assertIsInstance(prompt, str)
        self.assertIn("确认", prompt, "系统提示没有「确认」相关规则")


if __name__ == "__main__":
    unittest.main()
