"""离线端到端验收：不联网、不需要 API Key、不消耗额度。

做法：用 monkeypatch 替换 ``agent.llm.chat`` 返回固定的 message 对象，
并把 ``DATA_DIR`` 指向临时目录，真实验证 LangGraph 图与工具执行链路：

1. 纯文本回复：写入 user + assistant 两条历史。
2. 模型返回 tool_calls（``save_note``）：经 ``_execute_tool`` 执行，
   工具结果进入状态，再次回调模型生成最终文本，待办落盘。
3. 模型持续返回 tool_calls：受 ``TOOL_CALL_LIMIT`` 限制，不会死循环。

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
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def _make_message(content: str | None = None, tool_calls: list[Any] | None = None) -> Any:
    """构造与 openai message 字段对齐的假消息。"""
    return SimpleNamespace(content=content, tool_calls=tool_calls)


def _make_tool_call(name: str, arguments: dict[str, Any], call_id: str) -> Any:
    """构造一个 function tool_call（arguments 为 JSON 字符串）。"""
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(
            name=name,
            arguments=json.dumps(arguments, ensure_ascii=False),
        ),
    )


def _offline(stubs: dict[str, Any]) -> ExitStack:
    """返回上下文：禁用真实客户端，并按需替换 ``llm.chat``。"""
    stack = ExitStack()
    stack.enter_context(
        patch(
            "agent.llm.get_client",
            side_effect=AssertionError("离线验收不应创建真实模型客户端"),
        )
    )
    stack.enter_context(patch("agent.llm.chat", side_effect=stubs["chat"]))
    return stack


def _initial_state(user_input: str) -> dict[str, Any]:
    """构造与 run_agent 一致的初始状态，便于直接 invoke 观察完整状态。"""
    return {
        "user_input": user_input,
        "pending_tool_calls": [],
        "tool_results": [],
        "error": None,
    }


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

    report: dict[str, Any] = {"scenarios": {}}

    with tempfile.TemporaryDirectory(prefix="agent-e2e-offline-") as temp_root:
        root = Path(temp_root)

        # ---- 0. 图真实编译 ----
        compiled = build_graph()
        try:
            node_names = set(compiled.get_graph().nodes)
        except Exception:  # 不同 langgraph 版本 API 略有差异
            node_names = set()
        required_nodes = {"load_state", "model_node", "tool_node", "reply_node"}
        assert required_nodes <= node_names, f"图节点不完整：{sorted(node_names)}"
        report["graph"] = {
            "compiled": True,
            "nodes": sorted(node_names),
            "type": type(compiled).__name__,
        }

        # ---- 1. 无 tool_calls：纯文本回复 + 历史落盘 ----
        data1 = root / "scenario1"
        with patch.dict(
            os.environ,
            {"DATA_DIR": str(data1), "OPENAI_API_KEY": "", "TOOL_CALL_LIMIT": "3"},
        ):
            with _offline({"chat": lambda messages, **kwargs: _make_message("你好，我在。")}):
                reply1 = run_agent("你好")
            history = memory.load_history(10)

        assert reply1 == "你好，我在。", reply1
        assert [item["role"] for item in history] == ["user", "assistant"], history
        assert history[0]["content"] == "你好", history
        assert history[1]["content"] == reply1, history
        report["scenarios"]["plain_chat"] = {
            "reply": reply1,
            "history_roles": [item["role"] for item in history],
            "history_count": len(history),
        }

        # ---- 2. tool_calls -> save_note -> 回调模型 -> 待办落盘 ----
        data2 = root / "scenario2"
        model_calls: list[list[dict[str, Any]]] = []

        def chat_with_one_tool_call(messages: list[dict[str, Any]], **kwargs: Any) -> Any:
            model_calls.append(messages)
            if len(model_calls) == 1:
                return _make_message(
                    tool_calls=[
                        _make_tool_call("save_note", {"text": "明天下午三点开会"}, "call_note_1")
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
            with _offline({"chat": chat_with_one_tool_call}):
                with patch.object(graph_mod, "_execute_tool", side_effect=spy_execute):
                    result2 = compiled.invoke(_initial_state("明天下午三点要开会"))
            todos = memory.load_todos()

        tool_results = result2.get("tool_results") or []
        assert executed == [("save_note", {"text": "明天下午三点开会"})], executed
        assert len(tool_results) == 1, tool_results
        assert tool_results[0]["tool"] == "save_note", tool_results
        assert tool_results[0]["result"]["ok"] is True, tool_results
        assert len(model_calls) == 2, "工具执行后应再次回调模型"
        assert result2.get("reply") == "已为你记下：明天下午三点开会。", result2.get("reply")
        assert len(todos) == 1, todos
        assert todos[0]["text"] == "明天下午三点开会", todos
        assert todos[0]["status"] == "pending", todos
        report["scenarios"]["tool_call_save_note"] = {
            "executed": [name for name, _ in executed],
            "tool_results": tool_results,
            "model_calls": len(model_calls),
            "reply": result2.get("reply"),
            "todos": todos,
        }

        # ---- 3. 持续 tool_calls：受 TOOL_CALL_LIMIT 限制，不死循环 ----
        data3 = root / "scenario3"
        loop_calls: list[int] = []

        def chat_always_tool_call(messages: list[dict[str, Any]], **kwargs: Any) -> Any:
            loop_calls.append(1)
            return _make_message(
                content="",
                tool_calls=[_make_tool_call("save_note", {"text": "循环测试"}, "call_loop")],
            )

        with patch.dict(
            os.environ,
            {"DATA_DIR": str(data3), "OPENAI_API_KEY": "", "TOOL_CALL_LIMIT": "2"},
        ):
            with _offline({"chat": chat_always_tool_call}):
                result3 = compiled.invoke(
                    _initial_state("循环测试"),
                    config={"recursion_limit": 20},
                )
            todos3 = memory.load_todos()

        assert len(result3.get("tool_results") or []) == 2, result3.get("tool_results")
        assert result3.get("reply"), "达到上限后仍应给出兜底回复"
        assert len(loop_calls) <= 3, loop_calls
        assert len(todos3) == 2, todos3
        report["scenarios"]["tool_call_limit"] = {
            "limit": 2,
            "tool_executions": len(result3.get("tool_results") or []),
            "model_calls": len(loop_calls),
            "reply": result3.get("reply"),
            "todos_count": len(todos3),
        }

    report["ok"] = True
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print("E2E_OFFLINE_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())