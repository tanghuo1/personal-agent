"""阶段 2 工具注册表 OpenAI schema 验收。"""

from __future__ import annotations

import importlib.util
import unittest


class RegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        try:
            available = importlib.util.find_spec("tools.registry") is not None
        except ModuleNotFoundError:
            available = False
        if not available:
            self.skipTest("tools.registry 尚未合并")

    def test_schemas_use_openai_function_format(self) -> None:
        """覆盖规格 3.2.1：工具 schema 为 OpenAI function 格式。"""
        from tools.registry import get_tool_schemas

        schemas = get_tool_schemas()
        self.assertIsInstance(schemas, list)
        self.assertTrue(schemas, "注册表至少应暴露一个工具")
        for schema in schemas:
            self.assertEqual(schema["type"], "function")
            function = schema["function"]
            self.assertIsInstance(function["name"], str)
            self.assertTrue(function["name"])
            self.assertIsInstance(function["description"], str)
            self.assertIsInstance(function["parameters"], dict)
            self.assertEqual(function["parameters"].get("type"), "object")

    def test_unknown_handler_returns_none(self) -> None:
        """覆盖规格 3.2.1：未知工具名返回 None。"""
        from tools.registry import get_handler

        self.assertIsNone(get_handler("unknown_tool_for_test"))


if __name__ == "__main__":
    unittest.main()
