"""工具的统一返回结构、参数校验和安全边界验收。"""

from __future__ import annotations

import importlib
import importlib.util
import os
import tempfile
import unittest
from unittest.mock import patch


class ToolTests(unittest.TestCase):
    def setUp(self) -> None:
        required_modules = (
            "agent.config",
            "agent.memory",
            "tools.file_reader",
            "tools.notes",
            "tools.summarize",
            "tools.todo_tools",
        )
        try:
            missing_modules = [
                name for name in required_modules if importlib.util.find_spec(name) is None
            ]
        except ModuleNotFoundError:
            missing_modules = list(required_modules)
        if missing_modules:
            self.skipTest(f"应用工具或记忆模块尚未合并：{', '.join(missing_modules)}")

        self.temp_dir = tempfile.TemporaryDirectory(prefix="personal-agent-tools-")
        self.addCleanup(self.temp_dir.cleanup)
        self.env = patch.dict(os.environ, {"DATA_DIR": self.temp_dir.name})
        self.env.start()
        self.addCleanup(self.reload_memory_modules)
        self.addCleanup(self.env.stop)

        self.reload_memory_modules()

    def reload_memory_modules(self) -> None:
        if importlib.util.find_spec("agent") is None:
            return
        import agent.config as config
        import agent.memory as memory

        importlib.reload(config)
        if hasattr(memory, "__path__"):
            for name in ("paths", "preferences", "todos", "history"):
                try:
                    module = importlib.import_module(f"agent.memory.{name}")
                except ModuleNotFoundError as error:
                    if error.name != f"agent.memory.{name}":
                        raise
                    continue
                importlib.reload(module)
        importlib.reload(memory)
        self.memory = memory
        for name in ("file_reader", "notes", "registry", "summarize", "todo_tools"):
            try:
                module = importlib.import_module(f"tools.{name}")
            except ModuleNotFoundError as error:
                if error.name not in {f"tools.{name}", "tools"}:
                    raise
                continue
            importlib.reload(module)

    def assert_tool_result(self, result: object, expected_ok: bool) -> None:
        self.assertIsInstance(result, dict)
        self.assertEqual(set(result), {"ok", "data", "message"})
        self.assertIs(type(result["ok"]), bool)
        self.assertIsInstance(result["data"], dict)
        self.assertIsInstance(result["message"], str)
        self.assertEqual(result["ok"], expected_ok)

    def test_tools_use_standard_result_shape(self) -> None:
        """覆盖规格 3.1.4：成功和缺参数工具结果均含统一字段。"""
        from tools.file_reader import read_text_file
        from tools.notes import save_note
        from tools.summarize import summarize_items
        from tools.todo_tools import add_todo, complete_todo, list_todos

        self.assert_tool_result(summarize_items({"items": ["第一条", "第二条"]}), True)
        self.assert_tool_result(save_note({"text": "隔离目录中的测试笔记"}), True)
        self.assert_tool_result(add_todo({"text": "隔离目录中的另一条待办"}), True)
        self.assert_tool_result(list_todos({}), True)
        todo = self.memory.add_todo("供完成工具测试的待办")
        self.assert_tool_result(complete_todo({"id": todo["id"]}), True)
        self.assert_tool_result(read_text_file({"path": "README.md"}), True)
        self.assert_tool_result(summarize_items({}), False)
        self.assert_tool_result(save_note({}), False)
        self.assert_tool_result(add_todo({}), False)
        self.assert_tool_result(complete_todo({}), False)
        self.assert_tool_result(read_text_file({}), False)

    def test_missing_todo_id_and_path_traversal_fail_safely(self) -> None:
        """覆盖规格 3.1.4、3.3.3：未知待办 id 和越界文件路径均失败。"""
        from tools.file_reader import read_text_file
        from tools.todo_tools import add_todo, complete_todo

        self.assert_tool_result(complete_todo({"id": "todo_does_not_exist"}), False)
        self.assert_tool_result(add_todo({}), False)
        self.assert_tool_result(complete_todo({}), False)
        self.assert_tool_result(read_text_file({}), False)
        self.assert_tool_result(read_text_file({"path": "../AGENT_SPEC.md"}), False)


if __name__ == "__main__":
    unittest.main()
