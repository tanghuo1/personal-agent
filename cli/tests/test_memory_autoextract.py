"""阶段 C′ M1：对话结束后自动提炼长期事实。

覆盖：
- mock LLM 返回 2 条 → 写入成功；同样输入再跑一次不重复写；
- mock LLM 返回空数组 → 不写；
- mock LLM 抛异常 → 不崩溃、facts 不变；
- 消息数低于阈值 → 不调用 LLM。

隔离：每个用例一个临时 ``DATA_DIR``；提炼调用通过 ``llm_call`` 注入，
不触碰真实网关。
"""

from __future__ import annotations

import importlib
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


def _reply(content: str) -> SimpleNamespace:
    """构造与 ``llm.chat`` 返回值同构的假消息。"""
    return SimpleNamespace(content=content)


def _turn(count: int) -> list[dict]:
    """构造一条本轮消息序列（user/assistant 交替）。"""
    messages: list[dict] = []
    for index in range(count):
        role = "user" if index % 2 == 0 else "assistant"
        messages.append({"role": role, "content": f"第 {index + 1} 条消息"})
    return messages


class AutoExtractCase(unittest.TestCase):
    def setUp(self) -> None:
        self.memory = importlib.import_module("agent.memory")
        self.config = importlib.import_module("agent.config")
        self.temp_dir = tempfile.TemporaryDirectory(prefix="agent-autoextract-")
        self.addCleanup(self.temp_dir.cleanup)
        self.env = patch.dict(
            os.environ,
            {
                "DATA_DIR": self.temp_dir.name,
                "MEMORY_AUTOEXTRACT_ENABLED": "1",
                "MEMORY_AUTOEXTRACT_MIN_TURNS": "4",
                "MEMORY_AUTOEXTRACT_MAX_FACTS": "5",
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    @property
    def data_dir(self) -> Path:
        return Path(self.temp_dir.name)

    def facts(self) -> list[dict]:
        return self.memory.list_facts()

    def test_two_facts_written_then_deduplicated(self) -> None:
        """mock LLM 返回 2 条 → 写入；重复输入不再写。"""
        llm_call = Mock(
            return_value=_reply(
                '{"facts": ["用户偏好用简体中文回答", "项目根目录是 D:/私人agent"]}'
            )
        )

        added = self.memory.maybe_extract_facts(_turn(4), llm_call=llm_call)

        self.assertEqual(len(added), 2)
        facts = self.facts()
        self.assertEqual([item["id"] for item in facts], ["fact_001", "fact_002"])
        self.assertEqual(
            [item["text"] for item in facts],
            ["用户偏好用简体中文回答", "项目根目录是 D:/私人agent"],
        )

        # 同样输入再跑一次：去空白/标点/大小写后完全相同，应全部跳过。
        llm_call_again = Mock(
            return_value=_reply(
                '{"facts": ["用户偏好用简体中文回答。", "项目根目录是 D:/私人agent"]}'
            )
        )
        added_again = self.memory.maybe_extract_facts(_turn(4), llm_call=llm_call_again)

        self.assertEqual(added_again, [])
        self.assertEqual(len(self.facts()), 2, "重复事实不应再写入")
        self.assertEqual(llm_call_again.call_count, 1)

    def test_empty_facts_are_not_written(self) -> None:
        """mock LLM 返回空数组 → 不写。"""
        llm_call = Mock(return_value=_reply('{"facts": []}'))

        added = self.memory.maybe_extract_facts(_turn(4), llm_call=llm_call)

        self.assertEqual(added, [])
        self.assertEqual(self.facts(), [])

    def test_llm_exception_is_silent(self) -> None:
        """mock LLM 抛异常 → 不崩溃、facts 不变。"""
        self.memory.add_fact("已存在的事实")
        before = self.facts()
        llm_call = Mock(side_effect=RuntimeError("gateway exploded"))

        with self.assertLogs("agent.memory.extract", level="WARNING"):
            added = self.memory.maybe_extract_facts(_turn(4), llm_call=llm_call)

        self.assertEqual(added, [])
        self.assertEqual(self.facts(), before)

    def test_below_threshold_skips_llm(self) -> None:
        """消息数少于阈值（4）→ 不调用 LLM。"""
        llm_call = Mock(return_value=_reply('{"facts": ["不该写入"]}'))

        added = self.memory.maybe_extract_facts(_turn(3), llm_call=llm_call)

        self.assertEqual(added, [])
        self.assertEqual(llm_call.call_count, 0)
        self.assertEqual(self.facts(), [])


if __name__ == "__main__":
    unittest.main()
