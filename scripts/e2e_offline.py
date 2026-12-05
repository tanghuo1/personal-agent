"""离线端到端验收（阶段 2）：不联网、不需要 API Key、不消耗额度。

做法：monkeypatch ``agent.llm.chat`` 返回固定 message，并把 ``DATA_DIR``
指向临时目录，真实验证 LangGraph 图 + 工具注册表 + function calling 链路：

1. 纯文本回复：模型无 tool_calls，回复入历史。
2. add_todo：模型返回 tool_calls，经 ``get_handler``/``_execute_tool`` 执行，
   结果以 ``role: "tool"`` 消息回传后再次调用模型，待办落盘。
3. 未知工具名：工具错误兜底，不崩溃。
4. 参数 JSON 损坏：解析失败兜底，不崩溃。
5. 持续 tool_calls：受 ``TOOL_CALL_LIMIT`` 限制，不死循环。
6. 新增工具只登记注册表：graph 节点不改即可执行。

注册表优先使用真实的 ``tools.registry``；若该文件尚未合并（并行开发期），
脚本会临时用真实工具函数构造一个只存在于内存中的最小注册表，
所以脚本仍可复跑，并在输出里标注 ``registry_source``。

运行：
    .venv/Scripts/python.exe scripts/e2e_offline.py
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------
def _make_message(content: str | None = None, tool_calls: list[Any] | None = None) -> Any:
    """构造与 openai message 字段对齐的假消息。"""
    return SimpleNamespace(content=content, tool_calls=tool_calls)


def _make_tool_call(name: str, arguments: dict[str, Any] | str, call_id: str) -> Any:
    """构造 function tool_call；arguments 可为 dict 或原始 JSON 字符串。"""
    raw = arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(name=name, arguments=raw),
    )


def _offline(chat: Callable[..., Any]) -> ExitStack:
    """禁用真实客户端并替换 llm.chat。"""
    stack = ExitStack()
    stack.enter_context(
        patch(
            "agent.llm.get_client",
            side_effect=AssertionError("离线验收不应创建真实模型客户端"),
        )
    )
    stack.enter_context(patch("agent.llm.chat", side_effect=chat))
    return stack


def _initial_state(user_input: str) -> dict[str, Any]:
    """构造与 run_agent 一致的初始状态，便于直接 invoke 观察完整状态。"""
    return {
        "user_input": user_input,
        "pending_tool_calls": [],
        "tool_results": [],
        "error": None,
    }


def _import_registry_module() -> Any:
    """导入真实的 tools.registry 模块（供临时登记新工具）。"""
    import tools.registry as registry_module

    return registry_module


def _make_extra_tool_spec(function: dict[str, Any], handler: Any) -> Any:
    """按注册表的 ToolSpec 构造一条临时工具登记。"""
    from tools.registry import ToolSpec

    return ToolSpec(
        name=function["name"],
        description=function.get("description", ""),
        parameters=function.get("parameters", {}),
        handler=handler,
        # 示例工具只回显参数，不改动工作区。
        mutating=False,
    )


# ---------------------------------------------------------------------------
# 注册表适配：真实优先，缺失时用内存最小注册表
# ---------------------------------------------------------------------------
def _fallback_registry() -> tuple[list[dict[str, Any]], Callable[[str], Any]]:
    """用真实工具函数构造最小注册表（仅内存，不写 tools/）。"""
    from tools.summarize import summarize_items
    from tools.todo_tools import add_todo

    handlers = {"summarize_items": summarize_items, "add_todo": add_todo}
    schemas = [
        {
            "type": "function",
            "function": {
                "name": "summarize_items",
                "description": "汇总多条文本要点，输出主题、关键结论和待跟进项。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "items": {"type": "array", "items": {"type": "string"}}
                    },
                    "required": ["items"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "add_todo",
                "description": "新增一条待办事项并持久化。",
                "parameters": {
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
            },
        },
    ]
    return schemas, lambda name: handlers.get(name)


def _resolve_registry(graph_mod: Any) -> tuple[str, list[dict[str, Any]], Callable[[str], Any], str | None]:
    """返回 (来源, schemas, get_handler, 说明)。"""
    if getattr(graph_mod, "_REGISTRY_AVAILABLE", False):
        try:
            from tools.registry import get_handler, get_tool_schemas

            schemas = get_tool_schemas()
            if schemas and get_handler("add_todo") is not None:
                return "real", schemas, get_handler, None
        except Exception as exc:  # 真实注册表异常时退回最小注册表
            reason = f"tools.registry 不可用：{exc}"
        else:
            reason = "tools.registry 返回空 schema 或缺少 add_todo"
    else:
        reason = "tools.registry 尚未合并"

    schemas, handler = _fallback_registry()
    return "fallback-stub", schemas, handler, reason


def main() -> int:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))

    # 确保即使某个路径漏打补丁也不会发起真实请求。
    os.environ["OPENAI_API_KEY"] = ""

    try:
        import agent.graph as graph_mod
        import agent.memory as memory
        from agent.graph import build_graph, run_agent
    except ImportError as exc:
        print(f"导入失败，请在项目虚拟环境中运行本脚本：{exc}")
        return 1

    source, schemas, handler, reason = _resolve_registry(graph_mod)
    report: dict[str, Any] = {
        "registry_source": source,
        "registry_note": reason,
        "scenarios": {},
    }

    with tempfile.TemporaryDirectory(prefix="agent-e2e-offline-") as temp_root:
        root = Path(temp_root)

        # 注册表缺失时，把最小注册表挂到 graph 的调用点上（与真实接口一致）。
        with ExitStack() as registry_stack:
            if source != "real":
                registry_stack.enter_context(
                    patch.object(graph_mod, "get_tool_schemas", side_effect=lambda: schemas)
                )
                registry_stack.enter_context(
                    patch.object(graph_mod, "get_handler", side_effect=handler)
                )

            # ---- 0. 图真实编译 & 无关键词路由 ----
            compiled = build_graph()
            try:
                node_names = set(compiled.get_graph().nodes)
            except Exception:  # 不同 langgraph 版本 API 略有差异
                node_names = set()
            required_nodes = {"load_state", "model_node", "tool_node", "reply_node"}
            assert required_nodes <= node_names, f"图节点不完整：{sorted(node_names)}"
            assert not hasattr(graph_mod, "_detect_intent"), "阶段2 不应保留关键词路由"
            assert not hasattr(graph_mod, "_SUMMARIZE_KEYWORDS"), "阶段2 不应保留关键词表"
            report["graph"] = {
                "compiled": True,
                "nodes": sorted(node_names),
                "type": type(compiled).__name__,
            }

            # ---- 1. 无 tool_calls：纯文本回复 + 历史落盘 ----
            data1 = root / "scenario1"
            seen_tools: list[Any] = []

            def chat_plain(messages: list[dict[str, Any]], **kwargs: Any) -> Any:
                seen_tools.append(kwargs.get("tools"))
                return _make_message("你好，我在。")

            with patch.dict(
                os.environ,
                {"DATA_DIR": str(data1), "OPENAI_API_KEY": "", "TOOL_CALL_LIMIT": "3"},
            ):
                with _offline(chat_plain):
                    reply1 = run_agent("你好")
                history = memory.load_history(10)

            assert reply1 == "你好，我在。", reply1
            assert seen_tools and seen_tools[0], "模型调用应携带 tools schema"
            assert [item["role"] for item in history] == ["user", "assistant"], history
            assert history[0]["content"] == "你好", history
            assert history[1]["content"] == reply1, history
            report["scenarios"]["plain_chat"] = {
                "reply": reply1,
                "tools_provided": len(seen_tools[0]),
                "history_roles": [item["role"] for item in history],
            }

            # ---- 2. tool_calls -> add_todo -> role:tool -> 回调模型 ----
            data2 = root / "scenario2"
            model_calls: list[list[dict[str, Any]]] = []

            def chat_with_one_tool_call(messages: list[dict[str, Any]], **kwargs: Any) -> Any:
                model_calls.append(messages)
                if len(model_calls) == 1:
                    return _make_message(
                        tool_calls=[
                            _make_tool_call("add_todo", {"text": "明天下午三点开会"}, "call_note_1")
                        ]
                    )
                return _make_message("已为你记下：明天下午三点开会。")

            executed: list[tuple[str, dict[str, Any]]] = []
            original_execute = graph_mod._execute_tool

            def spy_execute(name: str, params: dict[str, Any]) -> dict[str, Any]:
                executed.append((name, params))
                return original_execute(name, params)

            with patch.dict(
                os.environ,
                {"DATA_DIR": str(data2), "OPENAI_API_KEY": "", "TOOL_CALL_LIMIT": "3"},
            ):
                with _offline(chat_with_one_tool_call):
                    with patch.object(graph_mod, "_execute_tool", side_effect=spy_execute):
                        result2 = compiled.invoke(_initial_state("明天下午三点要开会"))
                todos = memory.load_todos()

            tool_results = result2.get("tool_results") or []
            assert executed == [("add_todo", {"text": "明天下午三点开会"})], executed
            assert len(tool_results) == 1, tool_results
            assert tool_results[0]["tool"] == "add_todo", tool_results
            assert tool_results[0]["result"]["ok"] is True, tool_results
            assert len(model_calls) == 2, "工具执行后应再次回调模型"
            followup_roles = [item.get("role") for item in model_calls[1]]
            assert "tool" in followup_roles, followup_roles
            tool_message = next(item for item in model_calls[1] if item.get("role") == "tool")
            assert tool_message["tool_call_id"] == "call_note_1", tool_message
            assert result2.get("reply") == "已为你记下：明天下午三点开会。", result2.get("reply")
            assert len(todos) == 1 and todos[0]["text"] == "明天下午三点开会", todos
            assert todos[0]["status"] == "pending", todos
            report["scenarios"]["tool_call_add_todo"] = {
                "executed": [name for name, _ in executed],
                "tool_result_ok": tool_results[0]["result"]["ok"],
                "followup_has_tool_message": tool_message["tool_call_id"],
                "model_calls": len(model_calls),
                "reply": result2.get("reply"),
                "todos": todos,
            }

            # ---- 3. 未知工具名：兜底不崩溃 ----
            data3 = root / "scenario3"
            unknown_calls: list[list[dict[str, Any]]] = []

            def chat_unknown_tool(messages: list[dict[str, Any]], **kwargs: Any) -> Any:
                unknown_calls.append(messages)
                if len(unknown_calls) == 1:
                    return _make_message(
                        tool_calls=[_make_tool_call("no_such_tool", {"x": 1}, "call_unknown")]
                    )
                return _make_message("该工具暂不可用，我直接回答你。")

            with patch.dict(
                os.environ,
                {"DATA_DIR": str(data3), "OPENAI_API_KEY": "", "TOOL_CALL_LIMIT": "3"},
            ):
                with _offline(chat_unknown_tool):
                    result3 = compiled.invoke(_initial_state("随便试试"))
            unknown_result = (result3.get("tool_results") or [{}])[0].get("result") or {}
            assert unknown_result.get("ok") is False, unknown_result
            assert "未知工具" in unknown_result.get("message", ""), unknown_result
            assert result3.get("reply") == "该工具暂不可用，我直接回答你。", result3.get("reply")
            report["scenarios"]["unknown_tool"] = {
                "tool_message": unknown_result.get("message"),
                "reply": result3.get("reply"),
            }

            # ---- 4. 参数 JSON 损坏：兜底不崩溃 ----
            data4 = root / "scenario4"
            bad_calls: list[list[dict[str, Any]]] = []

            def chat_bad_json(messages: list[dict[str, Any]], **kwargs: Any) -> Any:
                bad_calls.append(messages)
                if len(bad_calls) == 1:
                    return _make_message(
                        tool_calls=[_make_tool_call("add_todo", "{not valid json", "call_bad")]
                    )
                return _make_message("参数有点问题，请再说一次。")

            with patch.dict(
                os.environ,
                {"DATA_DIR": str(data4), "OPENAI_API_KEY": "", "TOOL_CALL_LIMIT": "3"},
            ):
                with _offline(chat_bad_json):
                    result4 = compiled.invoke(_initial_state("记一条坏参数"))
            bad_result = (result4.get("tool_results") or [{}])[0].get("result") or {}
            assert bad_result.get("ok") is False, bad_result
            assert "JSON 解析失败" in bad_result.get("message", ""), bad_result
            assert result4.get("reply") == "参数有点问题，请再说一次。", result4.get("reply")
            report["scenarios"]["bad_tool_json"] = {
                "tool_message": bad_result.get("message"),
                "reply": result4.get("reply"),
            }

            # ---- 5. 持续 tool_calls：受 TOOL_CALL_LIMIT 限制 ----
            data5 = root / "scenario5"
            loop_calls: list[list[dict[str, Any]]] = []

            def chat_always_tool_call(messages: list[dict[str, Any]], **kwargs: Any) -> Any:
                loop_calls.append(messages)
                return _make_message(
                    content="",
                    tool_calls=[
                        _make_tool_call(
                            "add_todo", {"text": "循环测试"}, f"call_loop_{len(loop_calls)}"
                        )
                    ],
                )

            with patch.dict(
                os.environ,
                {"DATA_DIR": str(data5), "OPENAI_API_KEY": "", "TOOL_CALL_LIMIT": "2"},
            ):
                with _offline(chat_always_tool_call):
                    result5 = compiled.invoke(
                        _initial_state("循环测试"),
                        config={"recursion_limit": 20},
                    )
                todos5 = memory.load_todos()

            assert len(result5.get("tool_results") or []) == 2, result5.get("tool_results")
            assert result5.get("reply"), "达到上限后仍应给出兜底回复"
            assert len(loop_calls) <= 3, loop_calls
            assert len(todos5) == 2, todos5
            report["scenarios"]["tool_call_limit"] = {
                "limit": 2,
                "tool_executions": len(result5.get("tool_results") or []),
                "model_calls": len(loop_calls),
                "reply": result5.get("reply"),
                "todos_count": len(todos5),
            }

            # ---- 6. 新增工具只登记注册表，graph 节点不改 ----
            data6 = root / "scenario6"
            extra_schema = {
                "type": "function",
                "function": {
                    "name": "echo_text",
                    "description": "回显文本（示例新增工具）。",
                    "parameters": {
                        "type": "object",
                        "properties": {"text": {"type": "string"}},
                        "required": ["text"],
                    },
                },
            }
            extra_handler = lambda params: {
                "ok": True,
                "data": {"echo": params.get("text")},
                "message": "已回显",
            }
            extended_schemas = list(schemas) + [extra_schema]

            def extended_handler(name: str) -> Any:
                if name == "echo_text":
                    return extra_handler
                return handler(name)

            # P1-2：分发前按注册表 schema 校验参数，所以“新增工具”必须真的
            # 登记进注册表；这里临时登记一条 ToolSpec，验证内核节点无需改动。
            extra_spec = _make_extra_tool_spec(extra_schema["function"], extra_handler)
            registry_module = _import_registry_module()
            original_registry = dict(registry_module.TOOL_REGISTRY)

            extra_calls: list[list[dict[str, Any]]] = []

            def chat_extra_tool(messages: list[dict[str, Any]], **kwargs: Any) -> Any:
                extra_calls.append(messages)
                if len(extra_calls) == 1:
                    return _make_message(
                        tool_calls=[_make_tool_call("echo_text", {"text": "hi"}, "call_extra")]
                    )
                return _make_message("回显完成。")

            with patch.dict(
                os.environ,
                {"DATA_DIR": str(data6), "OPENAI_API_KEY": "", "TOOL_CALL_LIMIT": "3"},
            ):
                registry_module.TOOL_REGISTRY["echo_text"] = extra_spec
                try:
                    with patch.object(
                        graph_mod, "get_tool_schemas", side_effect=lambda: extended_schemas
                    ):
                        with patch.object(graph_mod, "get_handler", side_effect=extended_handler):
                            with _offline(chat_extra_tool):
                                result6 = compiled.invoke(_initial_state("调用示例工具"))
                finally:
                    registry_module.TOOL_REGISTRY.clear()
                    registry_module.TOOL_REGISTRY.update(original_registry)
            extra_result = (result6.get("tool_results") or [{}])[0].get("result") or {}
            assert extra_result.get("ok") is True, extra_result
            assert extra_result.get("data", {}).get("echo") == "hi", extra_result
            assert result6.get("reply") == "回显完成。", result6.get("reply")
            report["scenarios"]["registry_extension"] = {
                "tool": "echo_text",
                "tool_result": extra_result,
                "reply": result6.get("reply"),
            }

    report["ok"] = True
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print("E2E_OFFLINE_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())