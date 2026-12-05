"""阶段 2 工具注册表 OpenAI schema 验收。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from agent.graph import build_graph

# 阶段 v2/v3 的 5 个业务工具：断言「包含它们」而不是「精确等于 5 个」。
# 阶段 I 新增了文件写/编辑、目录浏览、受控 shell、联网搜索/抓取共 6 个工具，
# 写死数量的旧断言会随工具集扩充而失效（规格 P3-12 只要求业务工具对模型可见）。
EXPECTED_BUSINESS_TOOLS = (
    "summarize_items",
    "add_todo",
    "list_todos",
    "complete_todo",
    "read_text_file",
)
# 阶段 I-B / I-C 新增的 6 个工具：必须在 schema 中且能解析到 handler。
PHASE_I_TOOLS = (
    "write_file",
    "edit_file",
    "list_dir",
    "run_shell",
    "web_search",
    "fetch_url",
)


class RegistryTests(unittest.TestCase):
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
        names = {schema["function"]["name"] for schema in schemas}
        self.assertTrue({"summarize_items", "add_todo"} <= names)
        # P3-12：echo_params 已标记 hidden，不下发给模型；
        # 业务工具只断言「包含既有 5 个」，不再写死总数（阶段 I 会继续扩充）。
        self.assertNotIn("echo_params", names)
        self.assertTrue(
            set(EXPECTED_BUSINESS_TOOLS) <= names,
            f"模型可见工具缺少既有业务工具：{set(EXPECTED_BUSINESS_TOOLS) - names}",
        )
        from tools.registry import get_handler

        self.assertIsNone(get_handler("save_note"))

    def test_phase_i_tools_are_registered_and_resolvable(self) -> None:
        """阶段 I-B / I-C：新增 6 个工具在 schema 中，且都能解析到 handler。"""
        from tools.registry import get_handler, get_tool_schemas

        names = {schema["function"]["name"] for schema in get_tool_schemas()}

        for tool in PHASE_I_TOOLS:
            with self.subTest(tool=tool):
                self.assertIn(tool, names, f"阶段 I 工具 {tool} 未下发给模型")
                self.assertTrue(callable(get_handler(tool)), f"{tool} 未解析到 handler")

        # 示例工具仍不下发给模型，只保留注册与直接调用能力（P3-12）。
        self.assertNotIn("echo_params", names)

    def test_unknown_handler_returns_none(self) -> None:
        """覆盖规格 3.2.1：未知工具名返回 None。"""
        from tools.registry import get_handler

        self.assertIsNone(get_handler("unknown_tool_for_test"))

    def test_registered_functions_resolve_to_handlers(self) -> None:
        """覆盖规格 3.2.1：对外 schema 中的函数名均能解析到 handler。"""
        from tools.registry import get_handler, get_tool_schemas

        for schema in get_tool_schemas():
            name = schema["function"]["name"]
            with self.subTest(tool=name):
                self.assertTrue(callable(get_handler(name)))

    def test_new_registered_handler_is_dispatchable_without_graph_changes(self) -> None:
        """覆盖规格 3.2.1、3.2.5 第 5 条：内核按注册表分派新增工具。"""
        from tools.registry import TOOL_REGISTRY, ToolSpec, get_tool_schemas

        expected = {"ok": True, "data": {"example": True}, "message": "示例工具已运行"}
        spec = ToolSpec(
            name="phase2_example",
            description="测试注册表新增 handler 无需更改 graph 节点。",
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
            handler=lambda params: expected,
            mutating=False,
        )
        data_dir = tempfile.TemporaryDirectory(prefix="personal-agent-registry-example-")
        self.addCleanup(data_dir.cleanup)
        model_call = {
            "id": "registered-example-call",
            "type": "function",
            "function": {"name": spec.name, "arguments": json.dumps({})},
        }
        env = {
            "DATA_DIR": data_dir.name,
            "OPENAI_API_KEY": "",
            "TOOL_CALL_LIMIT": "3",
        }
        with patch.dict(TOOL_REGISTRY, {spec.name: spec}):
            schemas = get_tool_schemas()
            registered_schema = next(
                schema
                for schema in schemas
                if schema["function"]["name"] == spec.name
            )
            with patch.dict(os.environ, env):
                with patch(
                    "agent.llm.chat",
                    side_effect=[
                        SimpleNamespace(content=None, tool_calls=[model_call]),
                        SimpleNamespace(content="示例工具已处理。", tool_calls=None),
                    ],
                ):
                    result = build_graph().invoke(
                        {
                            "user_input": "Run the registered example",
                            "pending_tool_calls": [],
                            "tool_results": [],
                            "error": None,
                        }
                    )

        self.assertEqual(registered_schema["type"], "function")
        self.assertEqual(len(result["tool_results"]), 1)
        self.assertEqual(result["tool_results"][0]["tool"], spec.name)
        self.assertEqual(result["tool_results"][0]["result"], expected)

    def test_removed_save_note_handler_is_not_registered(self) -> None:
        """覆盖 P1-3：仅保留 add_todo 作为待办写入 handler。"""
        from tools.registry import get_handler

        self.assertIsNone(get_handler("save_note"))
        self.assertIsNotNone(get_handler("add_todo"))


if __name__ == "__main__":
    unittest.main()
