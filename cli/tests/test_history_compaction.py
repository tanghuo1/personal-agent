"""P4-1 上下文压缩：token 预算、抽取式摘要与消息注入。"""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from agent import config, graph
from agent.context_audit import estimate_tokens
from agent.memory import CompactionResult, compact_history
from agent.memory.compaction import HISTORY_ENTRY_MAX_CHARS


def _entries(count: int, size: int = 100) -> list[dict[str, str]]:
    result: list[dict[str, str]] = []
    for index in range(count):
        role = "user" if index % 2 == 0 else "assistant"
        result.append({"role": role, "content": f"{role}-{index}-" + "x" * size})
    return result


class CompactHistoryTests(unittest.TestCase):
    def test_under_budget_returns_original(self) -> None:
        entries = _entries(2, 10)
        result = compact_history(entries, token_budget=10_000, keep_recent=1)
        self.assertIsInstance(result, CompactionResult)
        self.assertEqual(result.entries, entries)
        self.assertIsNone(result.summary)
        self.assertEqual(result.dropped, 0)
        self.assertEqual(result.tokens_before, result.tokens_after)
        expected = sum(estimate_tokens(item["content"]) for item in entries)
        self.assertEqual(result.tokens_before, expected)

    def test_over_budget_keeps_recent_and_summarizes_old(self) -> None:
        entries = _entries(6, 1000)
        result = compact_history(entries, token_budget=10, keep_recent=2)
        self.assertEqual([item["content"] for item in result.entries], [
            entries[-2]["content"],
            entries[-1]["content"],
        ])
        self.assertEqual(result.dropped, 4)
        self.assertIsNotNone(result.summary)
        assert result.summary is not None
        self.assertIn("共 4 条", result.summary)
        self.assertIn("以下是更早对话的摘要", result.summary)
        self.assertLess(result.tokens_after, result.tokens_before)
        self.assertEqual(
            result.tokens_after,
            sum(estimate_tokens(item["content"]) for item in result.entries)
            + estimate_tokens(result.summary),
        )

    def test_budget_disabled_returns_exact_input(self) -> None:
        entries = _entries(3, 100)
        result = compact_history(entries, token_budget=0, keep_recent=1)
        self.assertEqual(result.entries, entries)
        self.assertIsNone(result.summary)
        self.assertEqual(result.dropped, 0)
        self.assertEqual(result.tokens_before, result.tokens_after)

    def test_long_entry_is_truncated_in_the_middle(self) -> None:
        long_content = "A" * 2000 + "M" * 2400 + "Z" * 600
        entries = [
            {"role": "user", "content": "old"},
            {"role": "assistant", "content": long_content},
        ]
        result = compact_history(entries, token_budget=10, keep_recent=1)
        self.assertEqual(len(result.entries), 1)
        content = result.entries[0]["content"]
        self.assertTrue(content.startswith("A" * 2000))
        self.assertTrue(content.endswith("Z" * 600))
        self.assertIn("已截断 2400 字", content)
        self.assertLess(len(content), HISTORY_ENTRY_MAX_CHARS)

    def test_bad_entries_are_skipped_without_raising(self) -> None:
        entries = [
            42,
            {"role": "user"},
            {"content": "no role"},
            {"role": "assistant", "content": 123},
            {"role": "user", "content": "ok"},
            {"role": "assistant", "content": "fine"},
        ]
        result = compact_history(entries, token_budget=1, keep_recent=1)
        self.assertEqual([item["content"] for item in result.entries], ["fine"])
        self.assertEqual(result.dropped, 1)
        self.assertIsNotNone(result.summary)

    def test_non_list_input_is_safe(self) -> None:
        result = compact_history("not-a-list", token_budget=100, keep_recent=2)
        self.assertEqual(result.entries, [])
        self.assertIsNone(result.summary)
        self.assertEqual(result.dropped, 0)


class BuildMessagesSummaryTests(unittest.TestCase):
    def _state(self, summary: str | None) -> dict:
        state = {
            "preferences": {},
            "todos": [],
            "facts": [],
            "history": [{"role": "user", "content": "old question"}],
            "user_input": "new question",
            "mode": "normal",
        }
        if summary is not None:
            state["history_summary"] = summary
        return state

    def test_summary_is_second_system_message(self) -> None:
        messages = graph._build_messages(self._state("SUMMARY-TEXT"))
        self.assertEqual(messages[0]["role"], "system")
        self.assertEqual(messages[1], {"role": "system", "content": "SUMMARY-TEXT"})
        self.assertEqual(messages[2], {"role": "user", "content": "old question"})
        self.assertEqual(messages[-1], {"role": "user", "content": "new question"})

    def test_no_summary_inserts_nothing(self) -> None:
        messages = graph._build_messages(self._state(None))
        self.assertEqual(messages[0]["role"], "system")
        self.assertEqual(messages[1], {"role": "user", "content": "old question"})
        self.assertFalse(
            any(
                item.get("role") == "system"
                for item in messages[1:]
            )
        )


class ConfigCompactionSettingsTests(unittest.TestCase):
    def test_env_values_are_read(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agent-compact-config-") as temp:
            with mock.patch.dict(
                os.environ,
                {
                    "DATA_DIR": temp,
                    "HISTORY_TOKEN_BUDGET": "2000",
                    "HISTORY_KEEP_RECENT": "2",
                },
            ):
                settings = config.get_settings()
        self.assertEqual(settings.history_token_budget, 2000)
        self.assertEqual(settings.history_keep_recent, 2)

    def test_invalid_keep_recent_falls_back_to_default(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agent-compact-config-") as temp:
            with mock.patch.dict(
                os.environ,
                {"DATA_DIR": temp, "HISTORY_KEEP_RECENT": "-3"},
            ):
                settings = config.get_settings()
        self.assertEqual(settings.history_keep_recent, 4)


if __name__ == "__main__":
    unittest.main()
