"""阶段 3 工具验收：待办、文件读取、可插拔注册和异常边界。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent import graph
from agent.graph import run_agent


ROOT = Path(__file__).resolve().parents[1]

# 阶段 v2/v3 的 5 个业务工具：断言「包含它们」而不是「精确等于 5 个」。
# 阶段 I 新增了文件写/编辑、目录浏览、受控 shell、联网搜索/抓取共 6 个工具，
# 写死数量的旧断言会随工具集扩充而失效（P3-12 只要求这些业务工具对模型可见）。
LEGACY_BUSINESS_TOOLS = (
    "summarize_items",
    "add_todo",
    "list_todos",
    "complete_todo",
    "read_text_file",
)


class Phase3ToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.data_dir = tempfile.TemporaryDirectory(prefix="personal-agent-phase3-")
        self.addCleanup(self.data_dir.cleanup)
        self.environment = patch.dict(
            os.environ,
            {"DATA_DIR": self.data_dir.name, "OPENAI_API_KEY": ""},
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def assert_tool_result(self, result: object, expected_ok: bool) -> None:
        """校验工具固定返回结构。"""
        self.assertIsInstance(result, dict)
        assert isinstance(result, dict)  # 收窄类型供静态检查
        self.assertEqual(set(result), {"ok", "data", "message"})
        self.assertIs(type(result["ok"]), bool)
        self.assertIsInstance(result["data"], dict)
        self.assertIsInstance(result["message"], str)
        self.assertEqual(result["ok"], expected_ok)

    def test_todo_lifecycle_filters_completes_and_persists(self) -> None:
        """覆盖规格 3.3.1 第 1 项、3.3.3 第 1 条：待办全流程和状态持久化。"""
        from agent.memory import load_todos
        from tools.todo_tools import add_todo, complete_todo, list_todos

        added = add_todo({"text": "阶段 3 待办生命周期"})
        self.assert_tool_result(added, True)
        todo = added["data"]
        self.assertEqual(todo["status"], "pending")

        pending = list_todos({"status": "pending"})
        self.assert_tool_result(pending, True)
        self.assertEqual(pending["data"]["todos"], [todo])
        self.assertEqual(pending["data"]["count"], 1)
        self.assertEqual(list_todos({"status": "done"})["data"]["todos"], [])

        completed = complete_todo({"id": todo["id"]})
        self.assert_tool_result(completed, True)
        self.assertEqual(completed["data"]["status"], "done")
        done = list_todos({"status": "done"})
        self.assertEqual(done["data"]["todos"], [completed["data"]])

        persisted = load_todos()
        self.assertEqual(persisted, [completed["data"]])
        self.assertEqual(
            json.loads((Path(self.data_dir.name) / "todos.json").read_text(encoding="utf-8")),
            persisted,
        )

        missing = complete_todo({"id": "todo_does_not_exist"})
        self.assert_tool_result(missing, False)

    def test_file_reader_accepts_project_file_and_rejects_boundaries(self) -> None:
        """覆盖规格 3.3.1 第 2 项、3.3.3 第 2 条：文件读取路径安全边界。"""
        from tools.file_reader import read_text_file

        inside = read_text_file({"path": "README.md"})
        self.assert_tool_result(inside, True)
        inside_path = Path(inside["data"]["path"])
        self.assertTrue(inside_path.is_absolute(), f"应返回绝对路径：{inside_path}")
        self.assertTrue(inside_path.as_posix().endswith("README.md"))
        self.assertTrue(inside_path.is_file())
        self.assertEqual(inside["data"]["relativePath"], "README.md")
        self.assertIn("私人助理 Agent", inside["data"]["content"])

        parent = read_text_file({"path": "../AGENT_SPEC.md"})
        self.assert_tool_result(parent, False)

        absolute_inside = read_text_file({"path": str((ROOT / "README.md").resolve())})
        self.assert_tool_result(absolute_inside, True)
        self.assertEqual(
            Path(absolute_inside["data"]["path"]).resolve(),
            (ROOT / "README.md").resolve(),
            "绝对路径入参应回同一个文件的绝对路径",
        )
        self.assertEqual(absolute_inside["data"]["relativePath"], "README.md")

        with tempfile.TemporaryDirectory(prefix="personal-agent-outside-") as outside:
            outside_file = Path(outside) / "outside.txt"
            outside_file.write_text("项目外文件", encoding="utf-8")
            outside_result = read_text_file({"path": str(outside_file.resolve())})
        self.assert_tool_result(outside_result, False)

    def test_file_reader_truncates_long_content_with_marker(self) -> None:
        """覆盖规格 3.3.1 第 2 项：超长文本截断并标注。"""
        from tools.file_reader import MAX_CHARS, read_text_file

        with tempfile.TemporaryDirectory(
            prefix="personal-agent-long-file-", dir=ROOT
        ) as temp_root:
            long_file = Path(temp_root) / "long.txt"
            content = "长文本" * (MAX_CHARS // 2 + 100)
            long_file.write_text(content, encoding="utf-8")
            result = read_text_file(
                {"path": long_file.relative_to(ROOT).as_posix()}
            )

        self.assert_tool_result(result, True)
        self.assertTrue(result["data"]["truncated"])
        self.assertEqual(result["data"]["total_chars"], len(content))
        self.assertEqual(result["data"]["max_chars"], MAX_CHARS)
        self.assertIn("[内容已截断", result["data"]["content"])

    def test_registry_exposes_registered_and_example_handlers(self) -> None:
        """覆盖规格 3.3.3 第 3 条：注册工具可插拔且 echo 示例无需改 graph。"""
        from tools.example_tool import echo_params
        from tools.registry import TOOL_REGISTRY, get_handler, get_tool_schemas

        # R1：get_handler 对带能力标签的工具做守卫包装，spec 内保留原始 handler。
        self.assertIs(TOOL_REGISTRY["echo_params"].handler, echo_params)
        self.assertTrue(callable(get_handler("echo_params")))
        self.assertIsNone(get_handler("unregistered_phase3_tool"))
        names = {schema["function"]["name"] for schema in get_tool_schemas()}
        # P3-12：echo_params 只保留注册与直接调用能力，不再下发给模型。
        self.assertNotIn("echo_params", names, "echo_params 不应出现在模型可见 schema")
        self.assertTrue(
            set(LEGACY_BUSINESS_TOOLS) <= names,
            f"模型可见工具缺少既有业务工具：{set(LEGACY_BUSINESS_TOOLS) - names}",
        )
        echoed_handler = get_handler("echo_params")
        if echoed_handler is None:
            self.fail("get_handler('echo_params') 返回 None")
        echoed = echoed_handler({"phase": 3, "text": "可插拔"})
        self.assert_tool_result(echoed, True)
        self.assertEqual(echoed["data"], {"phase": 3, "text": "可插拔"})

    def test_handler_exception_does_not_escape_run_agent(self) -> None:
        """覆盖规格 3.3.3 第 4 条：工具异常不使主循环崩溃。"""
        tool_call = {
            "id": "phase3-error-call",
            "type": "function",
            "function": {
                "name": "echo_params",
                "arguments": json.dumps({"text": "触发异常"}, ensure_ascii=False),
            },
        }

        def failing_handler(params: dict) -> dict:
            raise RuntimeError("阶段 3 模拟工具异常")

        with patch(
            "agent.graph.get_handler", return_value=failing_handler
        ), patch(
            "agent.llm.chat",
            side_effect=[
                SimpleNamespace(content=None, tool_calls=[tool_call]),
                SimpleNamespace(content="工具异常已被安全处理。", tool_calls=None),
            ],
        ):
            result = run_agent("请执行一个会失败的工具")

        self.assertIsInstance(result, str)
        self.assertEqual(result, "工具异常已被安全处理。")

    def test_all_registered_tools_return_json_serializable_values(self) -> None:
        """覆盖规格 3.3.2、3.3.3 第 4 条：所有登记工具结果可 JSON 序列化。"""
        from tools.registry import get_handler

        add_todo = get_handler("add_todo")
        if add_todo is None:
            self.fail("get_handler('add_todo') 返回 None")
        added = add_todo({"text": "序列化验收待办"})
        params_by_name = {
            "summarize_items": {"items": ["一条", "二条"]},
            "add_todo": {"text": "序列化验收待办 2"},
            "list_todos": {},
            "complete_todo": {"id": added["data"]["id"]},
            "read_text_file": {"path": "README.md"},
            "echo_params": {"text": "序列化"},
        }

        from tools.registry import get_tool_schemas

        visible = [schema["function"]["name"] for schema in get_tool_schemas()]
        self.assertTrue(
            set(LEGACY_BUSINESS_TOOLS) <= set(visible),
            f"模型可见工具缺少既有业务工具：{set(LEGACY_BUSINESS_TOOLS) - set(visible)}",
        )
        # 每个可见工具都必须能解析到 handler（阶段 I 新增工具的执行细节由各自用例覆盖）。
        for name in visible:
            with self.subTest(tool=name):
                self.assertTrue(callable(get_handler(name)), f"工具 {name} 未解析到 handler")
        for name in LEGACY_BUSINESS_TOOLS:
            handler = get_handler(name)
            if handler is None:
                self.fail(f"工具 {name} 未解析到 handler")
            with self.subTest(tool=name):
                result = handler(params_by_name[name])
                self.assert_tool_result(result, True)
                json.dumps(result, ensure_ascii=False)

        # P3-12：echo_params 虽不下发给模型，handler 仍可直接调用且结果可序列化。
        echo_handler = get_handler("echo_params")
        if echo_handler is None:
            self.fail("get_handler('echo_params') 返回 None")
        echoed = echo_handler(params_by_name["echo_params"])
        self.assert_tool_result(echoed, True)
        json.dumps(echoed, ensure_ascii=False)

    def test_summarize_enhanced_links_actions_and_legacy_fields(self) -> None:
        """覆盖阶段 D 汇总增强：新增 links/actions 且保留原有输出字段。"""
        from tools.summarize import summarize_items

        result = summarize_items(
            {
                "items": [
                    "请检查项目进度并安排后续工作",
                    "参考 https://example.com/guide 文档",
                    "再次查看 https://example.com/guide",
                ]
            }
        )
        self.assert_tool_result(result, True)
        data = result["data"]
        self.assertEqual(
            {"topic", "key_points", "follow_ups", "count", "links", "actions"},
            set(data),
        )
        self.assertEqual(data["count"], 3)
        self.assertEqual(data["links"], ["https://example.com/guide"])
        self.assertEqual(len(data["actions"]), 1)


class HandlerFailureSideEffectTests(unittest.TestCase):
    """handler 异常必须留下可判定/未知的副作用证据（重试保护）。"""

    def _execute(self, name: str, handler) -> tuple[dict, list[tuple[str, dict]]]:
        events: list[tuple[str, dict]] = []
        with (
            patch.object(graph, "_resolve_handler", return_value=handler),
            patch.object(graph, "_validate_tool_params", return_value=[]),
            patch.object(graph, "check_tool_permission", return_value=None),
        ):
            result = graph._execute_tool(
                name,
                {},
                observer=lambda event, payload: events.append((event, payload)),
            )
        return result, events

    def test_mutating_handler_exception_marks_side_effect_unknown(self) -> None:
        def boom(params: dict) -> dict:
            raise RuntimeError("磁盘写入中断")

        result, events = self._execute("write_file", boom)

        self.assertIs(result["ok"], False)
        self.assertEqual(
            result["data"],
            {
                "error_code": "handler_exception",
                "retryable": False,
                "side_effect_state": "unknown",
            },
        )
        # tool.end 事件必须携带同一份 data，供桌面端 errorData 判定重试风险。
        self.assertEqual(events[-1][0], "tool_end")
        self.assertEqual(events[-1][1]["result"]["data"], result["data"])

    def test_read_only_handler_exception_marks_no_side_effect(self) -> None:
        def boom(params: dict) -> dict:
            raise RuntimeError("读取失败")

        result, _ = self._execute("echo_params", boom)

        self.assertIs(result["ok"], False)
        self.assertEqual(result["data"]["error_code"], "handler_exception")
        self.assertIs(result["data"]["retryable"], False)
        self.assertEqual(result["data"]["side_effect_state"], "none")

    def test_mutating_malformed_result_marks_side_effect_unknown(self) -> None:
        result, events = self._execute("run_shell", lambda params: "不是结果字典")

        self.assertIs(result["ok"], False)
        self.assertEqual(result["data"]["error_code"], "invalid_result")
        self.assertIs(result["data"]["retryable"], False)
        self.assertEqual(result["data"]["side_effect_state"], "unknown")
        self.assertEqual(events[-1][1]["result"]["data"], result["data"])

    def test_mutating_ordinary_failure_marks_side_effect_unknown(self) -> None:
        """handler 正常返回 ok=False 的 mutating 工具也可能已产生副作用。"""

        def fail(params: dict) -> dict:
            return {
                "ok": False,
                "data": {"detail": "磁盘已满"},
                "message": "写入失败",
            }

        result, events = self._execute("write_file", fail)

        self.assertIs(result["ok"], False)
        # 原有 data 必须保留，只追加重试保护所需的证据字段。
        self.assertEqual(result["data"]["detail"], "磁盘已满")
        self.assertEqual(result["data"]["error_code"], "tool_error")
        self.assertIs(result["data"]["retryable"], False)
        self.assertEqual(result["data"]["side_effect_state"], "unknown")
        self.assertEqual(events[-1][0], "tool_end")
        self.assertEqual(events[-1][1]["result"]["data"], result["data"])

    def test_mutating_failure_preserves_existing_error_code(self) -> None:
        def fail(params: dict) -> dict:
            return {
                "ok": False,
                "data": {"error_code": "nonzero_exit", "exit_code": 2},
                "message": "命令返回非 0",
            }

        result, _ = self._execute("run_shell", fail)

        self.assertEqual(result["data"]["error_code"], "nonzero_exit")
        self.assertEqual(result["data"]["exit_code"], 2)
        self.assertIs(result["data"]["retryable"], False)
        self.assertEqual(result["data"]["side_effect_state"], "unknown")

    def test_mutating_explicit_no_side_effect_is_trusted(self) -> None:
        """handler 明确声明副作用为 none 时不得覆盖。"""
        data = {
            "error_code": "nonzero_exit",
            "exit_code": 2,
            "side_effect_state": "none",
        }

        def fail(params: dict) -> dict:
            return {"ok": False, "data": dict(data), "message": "命令返回非 0"}

        result, _ = self._execute("run_shell", fail)

        self.assertEqual(result["data"], data)

    def test_mutating_unknown_side_effect_state_strings_default_unknown(self) -> None:
        """非 none/unknown 的自述状态不可信，仍按未知副作用处理。"""

        def fail(params: dict) -> dict:
            return {
                "ok": False,
                "data": {"side_effect_state": "success", "detail": "自述不可信"},
                "message": "写入失败",
            }

        result, _ = self._execute("write_file", fail)

        self.assertEqual(result["data"]["side_effect_state"], "unknown")
        self.assertIs(result["data"]["retryable"], False)
        self.assertEqual(result["data"]["detail"], "自述不可信")

    def test_read_only_ordinary_failure_stays_retryable(self) -> None:
        def fail(params: dict) -> dict:
            return {
                "ok": False,
                "data": {"error_code": "io_error"},
                "message": "读取失败",
            }

        result, _ = self._execute("echo_params", fail)

        self.assertIs(result["ok"], False)
        self.assertEqual(result["data"], {"error_code": "io_error"})
        self.assertNotIn("side_effect_state", result["data"])

    def test_permission_denial_marks_no_side_effect(self) -> None:
        calls: list[str] = []

        def handler(params: dict) -> dict:
            calls.append("handler")
            return {"ok": True, "data": {}, "message": "不应执行"}

        def gate(name: str, params: dict, **kwargs: object) -> dict:
            return {
                "ok": False,
                "data": {"permission_blocked": "readonly"},
                "message": "只读模式拒绝",
            }

        with (
            patch.object(graph, "_resolve_handler", return_value=handler),
            patch.object(graph, "_validate_tool_params", return_value=[]),
            patch.object(graph, "check_tool_permission", gate),
        ):
            result = graph._execute_tool("write_file", {"path": "x.txt"})

        self.assertIs(result["ok"], False)
        self.assertEqual(result["data"]["permission_blocked"], "readonly")
        self.assertEqual(result["data"]["side_effect_state"], "none")
        self.assertEqual(calls, [])

    def test_schema_failure_marks_no_side_effect(self) -> None:
        calls: list[str] = []

        def handler(params: dict) -> dict:
            calls.append("handler")
            return {"ok": True, "data": {}, "message": "不应执行"}

        with (
            patch.object(graph, "_resolve_handler", return_value=handler),
            patch.object(graph, "_validate_tool_params", return_value=["缺少 path"]),
            patch.object(graph, "check_tool_permission", return_value=None),
        ):
            result = graph._execute_tool("write_file", {})

        self.assertIs(result["ok"], False)
        self.assertEqual(result["data"]["error_code"], "invalid_params")
        self.assertEqual(result["data"]["side_effect_state"], "none")
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
