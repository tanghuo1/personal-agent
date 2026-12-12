"""CLI v2 阶段 D/E：工具 schema 分发校验与集中配置回归。"""

from __future__ import annotations

import ast
import importlib
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent.graph import _execute_tool, _maybe_update_preferences, tool_node


class ToolParameterValidationTests(unittest.TestCase):
    def test_required_parameter_missing_is_rejected(self) -> None:
        """覆盖 P1-2：注册表拒绝缺少必填参数。"""
        from tools.registry import validate_params

        self.assertTrue(validate_params("add_todo", {}))

    def test_wrong_base_type_is_rejected(self) -> None:
        """覆盖 P1-2：注册表拒绝错误的基础类型。"""
        from tools.registry import validate_params

        self.assertTrue(validate_params("add_todo", {"text": ["非字符串"]}))

    def test_invalid_enum_is_rejected(self) -> None:
        """覆盖 P1-2：注册表拒绝 schema enum 之外的参数值。"""
        from tools.registry import validate_params

        self.assertTrue(validate_params("list_todos", {"status": "archived"}))

    def test_unknown_tool_is_rejected(self) -> None:
        """覆盖 P1-2：未知工具名无法通过分发前校验。"""
        from tools.registry import validate_params

        self.assertTrue(validate_params("unknown_phase_e_tool", {}))

    def test_valid_parameters_return_empty_errors(self) -> None:
        """覆盖 P1-2：合法参数返回空错误列表。"""
        from tools.registry import validate_params

        self.assertEqual(validate_params("add_todo", {"text": "写验收测试"}), [])
        self.assertEqual(validate_params("list_todos", {"status": "pending"}), [])
        self.assertEqual(validate_params("summarize_items", {"items": ["摘要"]}), [])

    def test_dispatch_rejects_schema_errors_before_calling_handler(self) -> None:
        """覆盖 P1-2：分发前 schema 错误时不进入 handler。"""
        with patch("agent.graph.get_handler") as handler:
            result = _execute_tool("add_todo", {"text": ["错误类型"]})

        self.assertEqual(result["ok"], False)
        self.assertIsInstance(result["data"], dict)
        self.assertTrue(result["message"])
        handler.assert_called_once_with("add_todo")


class ConfigSnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        import agent.config as config

        self.config = config
        self.temp_dir = tempfile.TemporaryDirectory(prefix="personal-agent-config-phasee-")
        self.addCleanup(self.temp_dir.cleanup)
        self.environment = patch.dict(os.environ, {}, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.addCleanup(importlib.reload, self.config)
        importlib.reload(self.config)
        os.environ["DATA_DIR"] = self.temp_dir.name

    def test_settings_uses_current_environment_without_module_snapshots(self) -> None:
        """覆盖 P2-5：运行时只从 get_settings 取值，不保留环境快照。"""
        snapshot_names = {
            "OPENAI_API_KEY",
            "OPENAI_BASE_URL",
            "AGENT_MODEL",
            "AGENT_TEMPERATURE",
            "AGENT_MAX_TOKENS",
            "HISTORY_LIMIT",
            "TOOL_CALL_LIMIT",
            "REQUEST_TIMEOUT",
            "LOG_LEVEL",
            "DATA_DIR",
            "MAGPIE_BASE_URL",
            "MAGPIE_API_KEY",
            # 旧名 MAGPIE_DEFAULT_MODEL 已随配置命名统一（P3-9）移除；新名 DEFAULT_MODEL
            # 是配置模块的合法常量（不是环境快照），不能列入本黑名单。
        }
        self.assertFalse(snapshot_names & vars(self.config).keys())
        tree = ast.parse(Path(self.config.__file__).read_text(encoding="utf-8"))
        imported_modules = {
            alias.name.split(".", 1)[0]
            for node in tree.body
            if isinstance(node, ast.Import)
            for alias in node.names
        } | {
            node.module.split(".", 1)[0]
            for node in tree.body
            if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module
        }
        self.assertNotIn("httpx", imported_modules)
        with patch.dict(
            os.environ,
            {
                "OPENAI_BASE_URL": "https://first.invalid/v1",
                "AGENT_MODEL": "model-one",
                "DATA_DIR": self.temp_dir.name,
            },
            clear=True,
        ):
            first = self.config.get_settings()
        with patch.dict(
            os.environ,
            {
                "OPENAI_BASE_URL": "https://second.invalid/v1",
                "AGENT_MODEL": "model-two",
                "DATA_DIR": self.temp_dir.name,
            },
            clear=True,
        ):
            second = self.config.get_settings()

        self.assertEqual(first.base_url, "https://first.invalid/v1")
        self.assertEqual(first.model, "model-one")
        self.assertEqual(second.base_url, "https://second.invalid/v1")
        self.assertEqual(second.model, "model-two")

    def test_settings_snapshot_contains_all_runtime_fields(self) -> None:
        """覆盖 P2-5：配置快照包含运行期所需全部字段。"""
        settings = self.config.get_settings()
        expected = {
            "api_key",
            "base_url",
            "model",
            "temperature",
            "max_tokens",
            "history_limit",
            "tool_call_limit",
            "request_timeout",
            "log_level",
            "data_dir",
            "magpie_base_url",
            "magpie_api_key",
            "default_model",
            "preferences_file",
            "todos_file",
            "history_file",
            "log_file",
        }
        self.assertTrue(expected <= set(dir(settings)))

    def test_settings_snapshot_keeps_magpie_values(self) -> None:
        """验证 Magpie 配置字段随常规 Settings 快照提供。"""
        self.assertEqual(
            self.config.get_settings().magpie_base_url,
            self.config.DEFAULT_MAGPIE_BASE_URL,
        )
        self.assertEqual(
            self.config.get_settings().magpie_api_key,
            self.config.DEFAULT_MAGPIE_API_KEY,
        )

    def test_config_does_not_export_environment_snapshots(self) -> None:
        """覆盖 P2-5：环境名只在 get_settings() 求值时读取。"""
        snapshot_names = {
            "OPENAI_API_KEY",
            "OPENAI_BASE_URL",
            "AGENT_MODEL",
            "AGENT_TEMPERATURE",
            "AGENT_MAX_TOKENS",
            "HISTORY_LIMIT",
            "TOOL_CALL_LIMIT",
            "REQUEST_TIMEOUT",
            "LOG_LEVEL",
            "DATA_DIR",
            "MAGPIE_BASE_URL",
            "MAGPIE_API_KEY",
            # 旧名 MAGPIE_DEFAULT_MODEL 已随配置命名统一（P3-9）移除；新名 DEFAULT_MODEL
            # 是配置模块的合法常量（不是环境快照），不能列入本黑名单。
        }
        self.assertFalse(snapshot_names & vars(self.config).keys())


class PhaseERemediationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.data_dir = tempfile.TemporaryDirectory(prefix="personal-agent-phasee-")
        self.addCleanup(self.data_dir.cleanup)
        self.environment = patch.dict(
            os.environ,
            {"DATA_DIR": self.data_dir.name, "TOOL_CALL_LIMIT": "2"},
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        import agent.config as config
        import agent.memory as memory

        importlib.reload(config)
        importlib.reload(memory.paths)
        importlib.reload(memory.preferences)
        importlib.reload(memory.todos)
        importlib.reload(memory.history)
        importlib.reload(memory)

    def test_file_reader_uses_fixed_project_root_when_working_directory_changes(self) -> None:
        """覆盖 P1-1：相对文件路径以固定项目根解析，不随 cwd 漂移。"""
        from tools.file_reader import read_text_file

        with tempfile.TemporaryDirectory(prefix="personal-agent-other-cwd-") as other_cwd:
            with patch("pathlib.Path.cwd", return_value=Path(other_cwd)):
                result = read_text_file({"path": "README.md"})
        self.assertTrue(result["ok"], result["message"])
        reported = Path(result["data"]["path"])
        self.assertTrue(reported.is_absolute(), f"应返回绝对路径：{reported}")
        self.assertTrue(reported.as_posix().endswith("README.md"))
        self.assertTrue(reported.is_file(), "返回的绝对路径应指向真实存在的文件")
        self.assertEqual(result["data"]["relativePath"], "README.md")

    def test_tool_node_truncates_a_batch_to_tool_call_limit(self) -> None:
        """覆盖 P2-6：单批 tool_calls 按上限裁剪执行。"""
        calls = [
            {"id": f"batch-{index}", "name": "echo_params", "params": {"n": index}}
            for index in range(5)
        ]
        prior_result = {"tool": "already-run", "result": {"ok": True}}
        with patch.dict(os.environ, {"TOOL_CALL_LIMIT": "2"}):
            with patch(
                "agent.graph._execute_tool",
                return_value={"ok": True, "data": {}, "message": "ok"},
            ) as execute:
                result = tool_node(
                    {
                        "pending_tool_calls": calls,
                        "tool_results": [prior_result],
                        "error": None,
                    }
                )

        self.assertEqual(execute.call_count, 1)
        self.assertEqual(len(result["tool_results"]), 2)

    def test_nickname_quoted_as_example_does_not_overwrite_preference(self) -> None:
        """覆盖 P2-7：引述中的弱称呼匹配不得更新昵称偏好。"""
        from agent.memory import load_preferences, save_preferences

        save_preferences({"name": "已有称呼", "tone": "现有语气", "extra": {}})
        _maybe_update_preferences("文档示例里写着：他说‘叫我小王’。")
        self.assertEqual(load_preferences()["name"], "已有称呼")

    def test_history_append_keeps_only_limit(self) -> None:
        """覆盖 P2-4：历史追加后最多保留 HISTORY_LIMIT 条。"""
        from agent.memory import append_history, load_history

        with patch.dict(os.environ, {"HISTORY_MAX_ENTRIES": "3"}):
            for index in range(5):
                append_history({"role": "user", "content": f"历史-{index}"})
            from agent.memory.paths import history_path

            # P2-3：历史文件是 JSONL（一行一条），不再是一个 JSON 数组。
            raw_history = [
                json.loads(line)
                for line in history_path().read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            retained = load_history(limit=10)
        self.assertEqual(len(raw_history), 3)
        self.assertEqual([row["content"] for row in retained], ["历史-2", "历史-3", "历史-4"])


class CliDebugSettingTests(unittest.TestCase):
    def setUp(self) -> None:
        try:
            available = importlib.util.find_spec("cli.render") is not None
        except ModuleNotFoundError:
            available = False
        if not available:
            self.skipTest("CLI renderer 尚未合并")

    def test_debug_setting_is_disabled_by_default(self) -> None:
        """核对 PERSONAL_AGENT_DEBUG 缺省安全关闭，避免展示原始 JSON。"""
        from cli.render import debug_enabled

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PERSONAL_AGENT_DEBUG", None)
            self.assertFalse(debug_enabled())

    def test_debug_setting_is_enabled_by_environment(self) -> None:
        """核对 PERSONAL_AGENT_DEBUG=1 时开启调试详情。"""
        from cli.render import debug_enabled

        with patch.dict(os.environ, {"PERSONAL_AGENT_DEBUG": "1"}):
            self.assertTrue(debug_enabled())


if __name__ == "__main__":
    unittest.main()
