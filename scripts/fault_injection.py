"""故障注入验收（规格 3.4.4 第 1、2 条）：不联网、不需要 API Key、可重复运行。

用临时 ``DATA_DIR`` 隔离数据与日志，依次注入三类故障：

1. 工具异常：某个 handler 抛异常 → 主流程不崩溃，返回工具错误 + 友好回复，
   日志出现 ERROR 及原因。
2. 记忆文件损坏：写入坏 JSON → 降级为默认值，不崩溃，日志出现 WARNING。
3. 模型异常：``llm.chat`` 抛异常 → 图内兜底为友好回复，后续对话仍可继续，
   日志出现 ERROR 及原因。

运行：
    .venv/Scripts/python.exe scripts/fault_injection.py
"""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def _make_message(content: str | None = None, tool_calls: list[Any] | None = None) -> Any:
    """构造与 openai message 字段对齐的假消息。"""
    return SimpleNamespace(content=content, tool_calls=tool_calls)


def _make_tool_call(name: str, arguments: dict[str, Any], call_id: str) -> Any:
    """构造一个 function tool_call。"""
    return SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(
            name=name, arguments=json.dumps(arguments, ensure_ascii=False)
        ),
    )


def _offline(chat: Callable[..., Any]) -> ExitStack:
    """禁用真实客户端并替换 llm.chat，确保全程无网络。"""
    stack = ExitStack()
    stack.enter_context(
        patch(
            "agent.llm.get_client",
            side_effect=AssertionError("故障注入验收不应创建真实模型客户端"),
        )
    )
    stack.enter_context(patch("agent.llm.chat", side_effect=chat))
    return stack


def _initial_state(user_input: str) -> dict[str, Any]:
    """构造与 run_agent 一致的初始状态，便于直接 invoke。"""
    return {
        "user_input": user_input,
        "pending_tool_calls": [],
        "tool_results": [],
        "error": None,
    }


def _flush_logs() -> None:
    """把日志 handler 缓冲刷到磁盘，便于断言日志内容。"""
    for handler in logging.getLogger().handlers:
        try:
            handler.flush()
        except Exception:
            pass


def main() -> int:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))

    with tempfile.TemporaryDirectory(prefix="agent-fault-injection-") as temp_root:
        root = Path(temp_root)
        # 在导入配置前设置环境，确保日志与记忆都落在临时目录。
        os.environ["DATA_DIR"] = str(root)
        os.environ["OPENAI_API_KEY"] = ""
        os.environ["LOG_LEVEL"] = "INFO"

        try:
            import agent.graph as graph_mod
            import agent.memory as memory
            from agent.graph import build_graph, run_agent
            from agent.logging_setup import setup_logging
        except ImportError as exc:
            print(f"导入失败，请在项目虚拟环境中运行本脚本：{exc}")
            return 1

        setup_logging()
        log_file = root / "agent.log"
        report: dict[str, Any] = {"scenarios": {}}

        compiled = build_graph()
        required_nodes = {"load_state", "model_node", "tool_node", "reply_node"}
        assert required_nodes <= set(compiled.get_graph().nodes), "图节点不完整"

        # ---- 1. 工具异常：handler 抛异常 -> 工具错误 dict + 友好回复 ----
        data1 = root / "scenario1-tool"
        real_get_handler = graph_mod.get_handler

        def _boom(params: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("注入的工具异常")

        def faulty_handler(name: str) -> Any:
            if name == "save_note":
                return _boom
            return real_get_handler(name)

        responses = [
            _make_message(
                tool_calls=[_make_tool_call("save_note", {"text": "故障注入笔记"}, "call_fault")],
            ),
            _make_message("工具出错了，我先用文字回复你。"),
        ]

        def chat_tool_fault(messages: list[dict[str, Any]], **kwargs: Any) -> Any:
            if responses:
                return responses.pop(0)
            return _make_message("后续对话仍然正常。")

        with patch.dict(
            os.environ,
            {"DATA_DIR": str(data1), "OPENAI_API_KEY": "", "TOOL_CALL_LIMIT": "3"},
        ):
            with _offline(chat_tool_fault):
                with patch.object(graph_mod, "get_handler", side_effect=faulty_handler):
                    result1 = compiled.invoke(_initial_state("请记一条会触发异常的笔记"))
                    continued1 = run_agent("后面一轮普通对话")

        tool_result = (result1.get("tool_results") or [{}])[0].get("result") or {}
        assert tool_result.get("ok") is False, tool_result
        assert "工具执行失败" in tool_result.get("message", ""), tool_result
        assert result1.get("reply") == "工具出错了，我先用文字回复你。", result1.get("reply")
        assert continued1 == "后续对话仍然正常。", continued1
        report["scenarios"]["tool_exception"] = {
            "tool_ok": tool_result.get("ok"),
            "tool_message": tool_result.get("message"),
            "reply": result1.get("reply"),
            "next_turn_reply": continued1,
        }

        # ---- 2. 记忆文件损坏：降级默认值，不崩溃 ----
        data2 = root / "scenario2-memory"
        data2.mkdir(parents=True, exist_ok=True)
        for name in ("preferences.json", "todos.json", "history.json"):
            (data2 / name).write_text("{broken json", encoding="utf-8")

        with patch.dict(os.environ, {"DATA_DIR": str(data2)}):
            prefs = memory.load_preferences()
            todos = memory.load_todos()
            history = memory.load_history(10)

        assert prefs.get("name") == "老大", prefs
        assert todos == [], todos
        assert history == [], history
        report["scenarios"]["memory_corruption"] = {
            "preferences_name": prefs.get("name"),
            "todos_count": len(todos),
            "history_count": len(history),
        }

        # ---- 3. 模型异常：llm.chat 抛异常 -> 友好回复，后续可继续 ----
        data3 = root / "scenario3-model"

        def chat_model_fault(messages: list[dict[str, Any]], **kwargs: Any) -> Any:
            raise RuntimeError("注入的模型异常")

        with patch.dict(
            os.environ,
            {"DATA_DIR": str(data3), "OPENAI_API_KEY": "", "TOOL_CALL_LIMIT": "3"},
        ):
            with _offline(chat_model_fault):
                reply3 = run_agent("你好")
            with _offline(lambda messages, **kwargs: _make_message("恢复后的正常回复")):
                reply3_next = run_agent("再来一次")

        assert reply3 == "模型服务暂时不可用，请稍后重试。", reply3
        assert reply3_next == "恢复后的正常回复", reply3_next
        report["scenarios"]["model_exception"] = {
            "reply": reply3,
            "next_turn_reply": reply3_next,
        }

        # ---- 日志断言：分级、原因、不泄露 Key/消息正文 ----
        _flush_logs()
        log_text = log_file.read_text(encoding="utf-8")
        assert "ERROR" in log_text, "日志应包含 ERROR 级别"
        assert "工具执行异常" in log_text and "注入的工具异常" in log_text, "日志缺少工具异常原因"
        assert "WARNING" in log_text and "JSON 损坏" in log_text, "日志缺少记忆降级 WARNING"
        assert "模型调用异常" in log_text and "注入的模型异常" in log_text, "日志缺少模型异常原因"
        assert "OPENAI_API_KEY" not in log_text, "日志不得出现 Key 名称或内容"

        report["log"] = {
            "has_error": "ERROR" in log_text,
            "has_warning": "WARNING" in log_text,
            "has_tool_reason": "注入的工具异常" in log_text,
            "has_memory_degrade": "JSON 损坏" in log_text,
            "has_model_reason": "注入的模型异常" in log_text,
            "log_path": str(log_file),
            "log_lines": len(log_text.splitlines()),
        }

        # Windows 下需先关闭文件 handler，临时目录才能被清理。
        logging.shutdown()

    report["ok"] = True
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print("FAULT_INJECTION_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())