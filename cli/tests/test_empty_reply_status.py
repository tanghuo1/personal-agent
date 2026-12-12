"""空回复终态：模型沉默（预算未耗尽）时必须重试一次，仍空则 empty_reply。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from starlette.testclient import TestClient

from agent import graph
from daemon import protocol
from daemon.server import create_app

FALLBACK = "工具已执行，但未能生成回复。"
HINT = "模型未输出内容，可重试"
RETRY_PROMPT = (
    "你刚才没有给出有效回复（内容为空，或请求了当前会话没有的工具）。"
    "请基于已有的工具结果，直接给出完整回复；"
    "不要调用工具，不要解释你在做什么。"
)


def tool_result(index: int, *, ok: bool = True) -> dict:
    return {
        "id": f"call-{index}",
        "tool": "summarize_items",
        "params": {"items": [f"步骤 {index}"]},
        "raw_arguments": "{}",
        "result": {"ok": ok, "data": {}, "message": "ok"},
    }


def model_state(results: list[dict]) -> dict:
    return {
        "user_input": "继续审计并写 tools-audit.md",
        "history": [],
        "preferences": {},
        "todos": [],
        "facts": [],
        "active_model": "test-model",
        "pending_tool_calls": [],
        "tool_results": results,
        "error": None,
        "mode": "normal",
        "stream": False,
    }


def empty_message() -> SimpleNamespace:
    return SimpleNamespace(content=None, tool_calls=None)


def make_tool_call(index: int) -> dict:
    return {
        "id": f"call-{index}",
        "type": "function",
        "function": {
            "name": "summarize_items",
            "arguments": json.dumps({"items": [f"步骤 {index}"]}, ensure_ascii=False),
        },
    }


class ModelNodeEmptyReplyTests(unittest.TestCase):
    """graph.model_node：空回复重试与 empty_reply 信号。"""

    def test_empty_twice_returns_empty_reply_signal_with_steps(self) -> None:
        state = model_state([tool_result(0), tool_result(1)])
        with mock.patch("agent.llm.chat", side_effect=[empty_message(), empty_message()]) as chat:
            result = graph.model_node(state)

        self.assertEqual(chat.call_count, 2, "空回复必须先重试一次")
        self.assertEqual(result["error"], graph._EMPTY_REPLY_ERROR)
        self.assertEqual(result["reply"], HINT)
        self.assertNotEqual(result["reply"], FALLBACK)
        self.assertEqual(result["messages"][-1]["content"], HINT)

    def test_retry_prompt_goes_into_system_and_disables_tools(self) -> None:
        state = model_state([tool_result(0)])
        with mock.patch(
            "agent.llm.chat",
            side_effect=[empty_message(), SimpleNamespace(content="完整报告", tool_calls=None)],
        ) as chat:
            result = graph.model_node(state)

        self.assertEqual(result["reply"], "完整报告")
        self.assertNotEqual(result.get("error"), graph._EMPTY_REPLY_ERROR)
        retry_kwargs = chat.call_args_list[1].kwargs
        self.assertIsNone(retry_kwargs.get("tools"), "重试不允许再带工具")
        retry_messages = chat.call_args_list[1].args[0]
        system_messages = [m for m in retry_messages if m.get("role") == "system"]
        self.assertTrue(system_messages)
        self.assertTrue(system_messages[0]["content"].endswith(RETRY_PROMPT))

    def test_empty_then_normal_uses_retry_content(self) -> None:
        state = model_state([tool_result(0), tool_result(1)])
        with mock.patch(
            "agent.llm.chat",
            side_effect=[empty_message(), SimpleNamespace(content="基于 2 条结果的回复。", tool_calls=None)],
        ) as chat:
            result = graph.model_node(state)

        self.assertEqual(chat.call_count, 2)
        self.assertEqual(result["reply"], "基于 2 条结果的回复。")
        self.assertNotIn("error", result)

    def test_model_outputting_legacy_fallback_is_retried(self) -> None:
        state = model_state([tool_result(0)])
        with mock.patch(
            "agent.llm.chat",
            side_effect=[
                SimpleNamespace(content=FALLBACK, tool_calls=None),
                SimpleNamespace(content="正常回复。", tool_calls=None),
            ],
        ):
            result = graph.model_node(state)

        self.assertEqual(result["reply"], "正常回复。")

    def test_run_agent_exposes_empty_reply_info_and_resets(self) -> None:
        with mock.patch.dict(os.environ, {"DATA_DIR": tempfile.mkdtemp(prefix="empty-reply-")}):
            with (
                mock.patch("agent.llm.chat", side_effect=[empty_message(), empty_message()]),
                mock.patch("agent.graph._ensure_mcp_registered_once"),
            ):
                reply = graph.run_agent(
                    "写报告", history=[], persist_history=False
                )
            self.assertEqual(reply, HINT)
            self.assertEqual(
                graph.get_last_empty_reply(),
                {"completed_steps": [], "hint": HINT},
            )

            with (
                mock.patch(
                    "agent.llm.chat",
                    return_value=SimpleNamespace(content="正常回复", tool_calls=None),
                ),
                mock.patch("agent.graph._ensure_mcp_registered_once"),
            ):
                self.assertEqual(
                    graph.run_agent("你好", history=[], persist_history=False),
                    "正常回复",
                )
            self.assertIsNone(
                graph.get_last_empty_reply(), "下一轮必须清掉上一轮的空回复状态"
            )


class DaemonEmptyReplyTests(unittest.TestCase):
    """真实图 + 假模型：turn.end 必须交付 empty_reply，而不是 done + fallback。"""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="personal-agent-empty-reply-")
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        self.app = create_app(
            {
                "data_dir": self.data_dir,
                "approval_timeout": 0.3,
                "web_dir": self.data_dir / "missing-web",
            }
        )
        self.client = TestClient(self.app)
        self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.token = self.app.state.daemon.token

    @contextmanager
    def open_socket(self, session_id: str = "s1"):
        with self.client.websocket_connect("/ws") as socket:
            hello = protocol.hello(self.token)
            hello.update(sessionId=session_id, lastSeq=0)
            socket.send_json(hello)
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_WELCOME)
            self.assertEqual(socket.receive_json()["type"], protocol.SERVER_SNAPSHOT)
            yield socket

    @staticmethod
    def until(socket, kind: str, name: str | None = None) -> dict:
        for _ in range(200):
            message = socket.receive_json()
            protocol.validate_server_message(message)
            if message["type"] == protocol.SERVER_ERROR:
                raise AssertionError(f"Daemon error: {message}")
            if (
                message["type"] == protocol.SERVER_RECEIPT
                and message["status"] == protocol.RECEIPT_REJECTED
            ):
                raise AssertionError(f"Daemon rejected request: {message}")
            if message["type"] == kind and (name is None or message.get("name") == name):
                return message
        raise AssertionError(f"Did not receive {kind} {name}")

    def run_prompt(self, text: str) -> dict:
        with self.open_socket("s1") as socket:
            socket.send_json(protocol.prompt("r1", "s1", text))
            return self.until(socket, protocol.SERVER_EVENT, protocol.EVENT_TURN_END)

    def test_daemon_empty_reply_after_tools_is_not_done(self) -> None:
        responses = [
            SimpleNamespace(content=None, tool_calls=[make_tool_call(0)]),
            empty_message(),  # 工具后模型沉默
            empty_message(),  # 重试仍沉默
        ]
        with mock.patch.dict(
            os.environ,
            {"DATA_DIR": self.temp.name, "TOOL_CALL_LIMIT": "12"},
        ):
            with (
                mock.patch("agent.llm.chat", side_effect=responses),
                mock.patch("agent.graph._ensure_mcp_registered_once"),
            ):
                end = self.run_prompt("继续审计并写 tools-audit.md")

        data = end["data"]
        self.assertEqual(data["status"], "empty_reply")
        self.assertNotEqual(data["status"], "done")
        self.assertEqual(data["reply"], HINT)
        self.assertNotEqual(data["reply"], FALLBACK)
        self.assertEqual(data["hint"], HINT)
        self.assertTrue(data["completed_steps"])
        self.assertIn("summarize_items", data["completed_steps"][0])
        self.assertFalse(data["budget"]["exhausted"], "预算没用完，不能走 paused_budget")
        self.assertEqual(data["budget"]["used"], 1)
        self.assertNotIn("error_code", data)
        turns = self.app.state.store.list_turns("s1")
        self.assertEqual(turns[0]["status"], "empty_reply")

    def test_daemon_empty_then_normal_reply_is_done(self) -> None:
        responses = [
            SimpleNamespace(content=None, tool_calls=[make_tool_call(0)]),
            empty_message(),
            SimpleNamespace(content="这是补全后的完整报告。", tool_calls=None),
        ]
        with mock.patch.dict(
            os.environ,
            {"DATA_DIR": self.temp.name, "TOOL_CALL_LIMIT": "12"},
        ):
            with (
                mock.patch("agent.llm.chat", side_effect=responses),
                mock.patch("agent.graph._ensure_mcp_registered_once"),
            ):
                end = self.run_prompt("继续审计并写 tools-audit.md")

        data = end["data"]
        self.assertEqual(data["status"], "done")
        self.assertEqual(data["reply"], "这是补全后的完整报告。")
        self.assertNotIn("completed_steps", data)
        self.assertNotIn("hint", data)
        self.assertFalse(data["budget"]["exhausted"])


if __name__ == "__main__":
    unittest.main()