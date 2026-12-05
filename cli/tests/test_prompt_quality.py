from __future__ import annotations

import unittest

from agent import graph


class PromptQualityTests(unittest.TestCase):
    def test_prompt_requires_steps_and_verification(self) -> None:
        prompt = graph._build_system_prompt({}, [], [])
        self.assertIn("多步骤任务", prompt)
        self.assertIn("核对关键事实", prompt)
        self.assertIn("工具失败", prompt)
        self.assertIn("不编造成功结果", prompt)

    def test_simple_qa_stays_concise(self) -> None:
        prompt = graph._build_system_prompt({}, [], [])
        self.assertIn("简单问答保持简洁", prompt)

    def test_prompt_requires_research_citations_and_fact_separation(self) -> None:
        """B09：联网调研必须引用实际抓取到的来源 URL，并区分事实与推断。"""
        prompt = graph._build_system_prompt({}, [], [])
        self.assertIn("来源 URL", prompt)
        self.assertIn("未实际抓取", prompt)
        self.assertIn("已验证事实", prompt)
        self.assertIn("推断", prompt)
        self.assertIn("不得编造", prompt)


if __name__ == "__main__":
    unittest.main()
