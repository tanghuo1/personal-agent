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


if __name__ == "__main__":
    unittest.main()
