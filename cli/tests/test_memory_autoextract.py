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


class AutoExtractBase(unittest.TestCase):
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


class AutoExtractCase(AutoExtractBase):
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


class ConflictUpdateCase(AutoExtractBase):
    """阶段 C′ M4：矛盾事实的 update 更新、降级与去重。"""

    def test_update_replaces_existing_fact(self) -> None:
        """旧事实「默认模型是 A」+ update 到该 id → 只剩 1 条且 text=B。"""
        self.memory.add_fact("默认模型是 A")
        llm_call = Mock(
            return_value=_reply(
                '{"facts": [{"text": "默认模型是 B", "action": "update", '
                '"target_id": "fact_001"}]}'
            )
        )

        written = self.memory.maybe_extract_facts(_turn(4), llm_call=llm_call)

        facts = self.facts()
        self.assertEqual(len(facts), 1, "update 不应新增条目")
        self.assertEqual(facts[0]["id"], "fact_001", "update 不应更换 id")
        self.assertEqual(facts[0]["text"], "默认模型是 B")
        self.assertTrue(facts[0]["updated_at"], "updated_at 未写入")
        self.assertEqual(len(written), 1)
        self.assertEqual(written[0]["text"], "默认模型是 B")
        self.assertEqual(written[0]["id"], "fact_001")

        # 提炼提示词里应带出现有事实清单（fact_id + 正文）。
        request = llm_call.call_args.args[0]
        system_prompt = request[0]["content"]
        self.assertIn("fact_001", system_prompt)
        self.assertIn("默认模型是 A", system_prompt)

    def test_unrelated_fact_is_appended(self) -> None:
        """不相关的新事实 → 追加，旧事实保持不变。"""
        self.memory.add_fact("默认模型是 A")
        llm_call = Mock(
            return_value=_reply(
                '{"facts": [{"text": "项目根目录是 D:/私人agent", "action": "add"}]}'
            )
        )

        written = self.memory.maybe_extract_facts(_turn(4), llm_call=llm_call)

        facts = self.facts()
        self.assertEqual(len(facts), 2)
        self.assertEqual(
            [item["text"] for item in facts],
            ["默认模型是 A", "项目根目录是 D:/私人agent"],
        )
        self.assertEqual(facts[1]["id"], "fact_002")
        self.assertEqual([item["text"] for item in written], ["项目根目录是 D:/私人agent"])

    def test_missing_target_id_degrades_to_add(self) -> None:
        """target_id 不存在 → 降级 add，不丢数据（旧事实保留）。"""
        self.memory.add_fact("默认模型是 A")
        llm_call = Mock(
            return_value=_reply(
                '{"facts": [{"text": "默认模型是 B", "action": "update", '
                '"target_id": "fact_999"}]}'
            )
        )

        with self.assertLogs("agent.memory.extract", level="WARNING"):
            written = self.memory.maybe_extract_facts(_turn(4), llm_call=llm_call)

        facts = self.facts()
        self.assertEqual(
            [item["text"] for item in facts], ["默认模型是 A", "默认模型是 B"]
        )
        self.assertEqual(facts[1]["id"], "fact_002")
        self.assertEqual([item["id"] for item in written], ["fact_002"])

    def test_update_failure_degrades_to_add(self) -> None:
        """update_fact 返回 False → 降级 add，正文不丢。"""
        self.memory.add_fact("默认模型是 A")
        llm_call = Mock(
            return_value=_reply(
                '{"facts": [{"text": "默认模型是 B", "action": "update", '
                '"target_id": "fact_001"}]}'
            )
        )

        with patch("agent.memory.extract.update_fact", return_value=False):
            written = self.memory.maybe_extract_facts(_turn(4), llm_call=llm_call)

        self.assertEqual(
            [item["text"] for item in self.facts()],
            ["默认模型是 A", "默认模型是 B"],
        )
        self.assertEqual([item["id"] for item in written], ["fact_002"])

    def test_update_duplicating_another_fact_is_skipped(self) -> None:
        """update 后文本与另一条重复 → 跳过该次更新，两条都保持原样。"""
        self.memory.add_fact("默认模型是 A")
        self.memory.add_fact("默认模型是 B")
        llm_call = Mock(
            return_value=_reply(
                '{"facts": [{"text": "默认模型是 B", "action": "update", '
                '"target_id": "fact_001"}]}'
            )
        )

        with self.assertLogs("agent.memory.extract", level="INFO"):
            written = self.memory.maybe_extract_facts(_turn(4), llm_call=llm_call)

        self.assertEqual(written, [])
        self.assertEqual(
            [item["text"] for item in self.facts()],
            ["默认模型是 A", "默认模型是 B"],
        )

    def test_legacy_string_and_new_object_entries_coexist(self) -> None:
        """老格式纯字符串按 add，新格式对象同轮混用。"""
        llm_call = Mock(
            return_value=_reply(
                '{"facts": ["老格式事实", '
                '{"text": "新格式事实", "action": "add"}]}'
            )
        )

        added = self.memory.maybe_extract_facts(_turn(4), llm_call=llm_call)

        self.assertEqual(
            [item["text"] for item in self.facts()], ["老格式事实", "新格式事实"]
        )
        self.assertEqual([item["id"] for item in added], ["fact_001", "fact_002"])


class RulesBlockCase(AutoExtractBase):
    """阶段 C′ M6：工作区规则参与提炼提示词与去重。"""

    _RULE = "提交前跑全量测试"

    def test_rule_covered_fact_is_not_written(self) -> None:
        """规则块里已有的约定，模型即使返回也不写入。"""
        llm_call = Mock(
            return_value=_reply('{"facts": [{"text": "提交前跑全量测试。", "action": "add"}]}')
        )

        with self.assertLogs("agent.memory.extract", level="INFO"):
            added = self.memory.maybe_extract_facts(
                _turn(4), llm_call=llm_call, rules_block=f"## 协作约定\n{self._RULE}\n"
            )

        self.assertEqual(added, [])
        self.assertEqual(self.facts(), [], "规则文件里已有的约定不应写成事实")

        system_prompt = llm_call.call_args.args[0][0]["content"]
        self.assertIn("以下是当前工作区已有的规则", system_prompt)
        self.assertIn(self._RULE, system_prompt, "规则块未附进提炼提示词")

    def test_unrelated_fact_is_written_with_rules(self) -> None:
        """规则块与返回事实无关 → 正常写入。"""
        llm_call = Mock(return_value=_reply('{"facts": ["用户偏好中文回答"]}'))

        added = self.memory.maybe_extract_facts(
            _turn(4), llm_call=llm_call, rules_block=self._RULE
        )

        self.assertEqual([item["text"] for item in added], ["用户偏好中文回答"])
        self.assertEqual(
            [item["text"] for item in self.facts()], ["用户偏好中文回答"]
        )

    def test_no_rules_block_keeps_legacy_behavior(self) -> None:
        """rules_block=None → 提示词不带规则段，写入行为与旧版一致。"""
        llm_call = Mock(return_value=_reply('{"facts": ["用户偏好中文回答"]}'))

        added = self.memory.maybe_extract_facts(
            _turn(4), llm_call=llm_call, rules_block=None
        )

        self.assertEqual([item["text"] for item in added], ["用户偏好中文回答"])
        system_prompt = llm_call.call_args.args[0][0]["content"]
        self.assertNotIn("以下是当前工作区已有的规则", system_prompt)

    def test_long_rules_block_is_truncated(self) -> None:
        """规则块超过 1500 字符 → 截断后注入，不报错。"""
        long_rules = "规则开头" + "x" * 1600 + "规则尾部"
        llm_call = Mock(return_value=_reply('{"facts": []}'))

        added = self.memory.maybe_extract_facts(
            _turn(4), llm_call=llm_call, rules_block=long_rules
        )

        self.assertEqual(added, [])
        system_prompt = llm_call.call_args.args[0][0]["content"]
        self.assertIn("规则开头", system_prompt)
        self.assertNotIn("规则尾部", system_prompt, "超长规则块未被截断")


class TurnExtractionRulesWiringCase(unittest.TestCase):
    """阶段 C′ M6：回合结束后的提炼调用传入工作区规则块。"""

    def test_after_turn_passes_rules_block(self) -> None:
        graph = importlib.import_module("agent.graph")
        captured: dict = {}

        def fake_extract(messages, **kwargs):
            captured["messages"] = messages
            captured.update(kwargs)
            return []

        class _ImmediateThread:
            def __init__(self, target=None, name=None, daemon=None):
                self._target = target

            def start(self) -> None:
                self._target()

        result = {
            "messages": [
                {"role": "user", "content": "你好"},
                {"role": "assistant", "content": "好的"},
            ],
            "history": [],
            "active_model": "test-model",
        }
        with patch.object(graph.memory, "maybe_extract_facts", side_effect=fake_extract), patch.object(
            graph.threading, "Thread", _ImmediateThread
        ), patch.object(
            graph.project_rules,
            "load_project_rules",
            return_value=([{"path": "CLAUDE.md"}], []),
        ), patch.object(
            graph.project_rules, "rules_prompt_block", return_value="提交前跑全量测试"
        ):
            graph._autoextract_facts_after_turn(result, persist_history=True)

        self.assertEqual(captured.get("rules_block"), "提交前跑全量测试")
        self.assertEqual([item["content"] for item in captured.get("messages")], ["你好", "好的"])


if __name__ == "__main__":
    unittest.main()
