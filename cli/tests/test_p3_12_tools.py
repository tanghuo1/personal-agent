"""P3-12 验收：示例工具 ``echo_params`` 不暴露给模型，但执行入口仍保留。

背景：注册表里 ``echo_params`` 是插拔演示工具，进入模型可见的工具 schema
会让模型误调用；v3 要求它从 ``get_tool_schemas()`` 中移除，
但 ``get_handler("echo_params")`` 仍需可执行（供测试/演示直接调用）。

注意：``tests/test_phase3_tools.py`` 中仍保留 v2 的 ``assertIn("echo_params", names)``，
与本契约冲突；本文件按 v3 要求断言，待实现合并后需同步调整那条旧断言。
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

# P3-12 要求仍对模型可见的业务工具（防止用「整体隐藏」蒙过断言）。
EXPECTED_BUSINESS_TOOLS = (
    "summarize_items",
    "add_todo",
    "list_todos",
    "complete_todo",
    "read_text_file",
)


def require_module(test_case: unittest.TestCase, name: str):
    """并行实现未合入时跳过依赖该模块的契约测试。"""
    try:
        available = importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        available = False
    if not available:
        test_case.skipTest(f"{name} 尚未合并")
    return importlib.import_module(name)


class EchoParamsContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = require_module(self, "tools.registry")
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="agent_p3_12_"))
        self.addCleanup(shutil.rmtree, str(self.tmp_dir), True)
        env = patch.dict(os.environ, {"DATA_DIR": str(self.tmp_dir), "NO_COLOR": "1"}, clear=False)
        env.start()
        self.addCleanup(env.stop)

    def test_echo_params_absent_from_tool_schemas(self) -> None:
        """P3-12：``get_tool_schemas()`` 不含 ``echo_params``。"""
        schemas = self.registry.get_tool_schemas()
        self.assertIsInstance(schemas, list)
        self.assertTrue(schemas, "工具 schema 列表为空，注册表异常")

        names = [
            (item.get("function") or {}).get("name")
            for item in schemas
            if isinstance(item, dict)
        ]
        self.assertNotIn(
            "echo_params",
            names,
            "echo_params 仍暴露在模型可见的工具 schema 中：P3-12 未合并",
        )
        # 其它业务工具仍在，避免用「整体清空」蒙过断言。
        self.assertIn("summarize_items", names)

    def test_business_tools_still_model_visible(self) -> None:
        """P3-12：只隐藏示例工具，业务工具仍全部对模型可见。"""
        schemas = self.registry.get_tool_schemas()
        names = {item["function"]["name"] for item in schemas}

        missing = [name for name in EXPECTED_BUSINESS_TOOLS if name not in names]
        self.assertEqual(missing, [], f"业务工具被误隐藏：{missing}")
        self.assertNotIn("echo_params", names)

    def test_every_schema_name_has_executable_handler(self) -> None:
        """P3-12：模型可见的每个工具都有可执行 handler（无悬空 schema）。"""
        schemas = self.registry.get_tool_schemas()

        dangling = [
            item["function"]["name"]
            for item in schemas
            if self.registry.get_handler(item["function"]["name"]) is None
        ]
        self.assertEqual(dangling, [], f"schema 存在但无可执行 handler：{dangling}")

    def test_schema_names_are_unique(self) -> None:
        """P3-12：工具 schema 名单无重复（隐藏标记不应引入重复项）。"""
        schemas = self.registry.get_tool_schemas()
        names = [item["function"]["name"] for item in schemas]

        duplicates = sorted({name for name in names if names.count(name) > 1})
        self.assertEqual(duplicates, [], f"工具 schema 名单重复：{duplicates}")

    def test_echo_params_kept_in_registry_for_demo(self) -> None:
        """P3-12：只从 schema 隐藏，注册表条目保留（供测试/演示直接调用）。"""
        tool_registry = getattr(self.registry, "TOOL_REGISTRY", None)
        if tool_registry is None:
            self.skipTest("注册表未暴露 TOOL_REGISTRY")
        self.assertIn("echo_params", tool_registry, "echo_params 被从注册表整体删除")

    def test_echo_params_handler_still_executable(self) -> None:
        """P3-12：``get_handler("echo_params")`` 仍可执行。"""
        handler = self.registry.get_handler("echo_params")
        self.assertIsNotNone(handler, "get_handler('echo_params') 返回 None：注册表被整体移除")
        result = handler({"phase": 3, "text": "仍可执行"})
        self.assertIsInstance(result, dict)
        self.assertTrue(result, "echo_params 返回空结果")
        blob = json.dumps(result, ensure_ascii=False)
        self.assertIn("仍可执行", blob, f"echo_params 未回显参数：{blob}")


if __name__ == "__main__":
    unittest.main()
