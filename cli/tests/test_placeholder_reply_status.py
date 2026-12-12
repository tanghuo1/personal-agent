"""上游占位文案：模型请求不存在的工具时，网关会用一句话替掉工具调用。

这类句子不是回复，turn 不能以 done 交付；必须走空回复重试，仍空则 empty_reply。
"""

from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from unittest import mock

from agent import graph

PLACEHOLDER = "(The model asked for a tool this session doesn't have.)"


def tool_result(index: int) -> dict:
    return {
        "id": f"call-{index}",
        "tool": "summarize_items",
        "params": {"items": [f"步骤 {index}"]},
        "raw_arguments": json.dumps({"items": [f"步骤 {index}"]}, ensure_ascii=False),
        "result": {"ok": True, "data": {}, "message": "ok"},
    }


def model_state(results: list[dict]) -> dict:
    return {
        "user_input": "审计 tools/ 下 17 个 py 文件并写 tools-audit.md",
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


def message(content: str | None, tool_calls=None) -> SimpleNamespace:
    return SimpleNamespace(content=content, tool_calls=tool_calls)


class PlaceholderIsEmptyReplyTests(unittest.TestCase):
    def test_placeholder_counts_as_empty(self) -> None:
        for text in (
            PLACEHOLDER,
            f"  {PLACEHOLDER}  ",
            "(the model requested a tool this session does not have)",
            "(The model asked for a tool that isn't available in this session.)",
            "（模型请求了当前会话中没有的工具）",
        ):
            with self.subTest(text=text):
                self.assertTrue(graph._is_empty_reply(text))

    def test_real_replies_are_not_empty(self) -> None:
        for text in (
            "审计完成，风险最高的是 tools/shell_tool.py 的 run_shell。",
            "(已按风险排序写入 tools-audit.md)",
            "我读了 8 个文件，其中 3 个函数可能抛未捕获异常。",
            "工具已执行完成，下面是结论：……",
        ):
            with self.subTest(text=text):
                self.assertFalse(graph._is_empty_reply(text))

    def test_placeholder_then_real_reply_uses_retry(self) -> None:
        state = model_state([tool_result(0)])
        with mock.patch(
            "agent.llm.chat",
            side_effect=[message(PLACEHOLDER), message("诚实进度：已读 8 个文件，剩余 9 个。")],
        ) as chat:
            result = graph.model_node(state)

        self.assertEqual(chat.call_count, 2)
        self.assertEqual(result["reply"], "诚实进度：已读 8 个文件，剩余 9 个。")
        self.assertNotEqual(result.get("error"), graph._EMPTY_REPLY_ERROR)
        self.assertIsNone(chat.call_args_list[1].kwargs.get("tools"), "重试不允许再带工具")

    def test_placeholder_twice_ends_with_empty_reply_not_done(self) -> None:
        state = model_state([tool_result(0), tool_result(1)])
        with mock.patch(
            "agent.llm.chat", side_effect=[message(PLACEHOLDER), message(PLACEHOLDER)]
        ):
            result = graph.model_node(state)

        self.assertEqual(result["error"], graph._EMPTY_REPLY_ERROR)
        self.assertEqual(result["reply"], graph._EMPTY_REPLY_HINT)
        self.assertNotEqual(result["reply"], PLACEHOLDER)


if __name__ == "__main__":
    unittest.main()
