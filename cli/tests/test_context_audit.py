from __future__ import annotations

import unittest

from agent.context_audit import build_context_snapshot, estimate_tokens


class ContextAuditTests(unittest.TestCase):
    def test_estimate_tokens_rounds_up(self) -> None:
        self.assertEqual(estimate_tokens(""), 0)
        self.assertEqual(estimate_tokens("a"), 1)
        self.assertEqual(estimate_tokens("abcd"), 1)
        self.assertEqual(estimate_tokens("abcde"), 2)

    def test_categories_exclude_free_when_window_unknown(self) -> None:
        snapshot = build_context_snapshot(
            [
                {"role": "system", "content": "s" * 40},
                {"role": "user", "content": "u" * 8},
                {"role": "assistant", "content": "a" * 4},
            ],
            [{"type": "function", "function": {"name": "x"}}],
        )
        self.assertTrue(snapshot["estimated"])
        self.assertEqual(snapshot["messageCount"], 3)
        self.assertEqual(snapshot["toolCount"], 1)
        self.assertEqual(snapshot["categories"]["system"], 10)
        self.assertEqual(snapshot["categories"]["messages"], 3)
        self.assertGreater(snapshot["categories"]["tools"], 0)
        self.assertEqual(snapshot["categories"]["skills"], 0)
        self.assertIsNone(snapshot["categories"]["free"])
        # skills 已并入 system，不重复计入 total。
        self.assertEqual(
            snapshot["totalEstimated"],
            sum(
                snapshot["categories"][key]
                for key in ("system", "messages", "tools")
            ),
        )

    def test_skills_section_is_estimated_without_double_counting(self) -> None:
        system = "基础提示\n\n[可用技能]\n- pdf：读取 PDF\n- doc：生成文档"
        snapshot = build_context_snapshot(
            [{"role": "system", "content": system}], None
        )
        self.assertGreater(snapshot["categories"]["skills"], 0)
        self.assertEqual(
            snapshot["totalEstimated"],
            snapshot["categories"]["system"]
            + snapshot["categories"]["messages"]
            + snapshot["categories"]["tools"],
        )

    def test_staged_skill_section_is_also_counted(self) -> None:
        system = "基础提示\n\n[已加载技能 demo]\n正文内容"
        snapshot = build_context_snapshot(
            [{"role": "system", "content": system}], None
        )
        self.assertGreater(snapshot["categories"]["skills"], 0)

    def test_free_window_is_clamped(self) -> None:
        snapshot = build_context_snapshot(
            [{"role": "system", "content": "x" * 400}],
            None,
            context_window=100,
        )
        self.assertEqual(snapshot["contextWindow"], 100)
        self.assertEqual(snapshot["categories"]["free"], 0)


if __name__ == "__main__":
    unittest.main()
