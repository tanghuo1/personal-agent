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


class PermissionModePromptTests(unittest.TestCase):
    """系统提示必须声明本轮权限模式：模型无法从工具结果推断它。"""

    def _prompt(self, mode: str | None) -> str:
        return graph._build_system_prompt({}, [], [], permission_mode=mode)

    def test_each_mode_is_stated_explicitly(self) -> None:
        cases = {
            "readonly": ("只读（readonly）", "一律被拒绝"),
            "ask": ("询问（ask）", "needs_confirmation"),
            "auto": ("自动（auto）", "不需要逐次确认"),
        }
        for mode, (label, detail) in cases.items():
            with self.subTest(mode=mode):
                prompt = self._prompt(mode)
                self.assertIn("当前权限模式", prompt)
                self.assertIn(label, prompt)
                self.assertIn(detail, prompt)

    def test_modes_are_mutually_exclusive_in_prompt(self) -> None:
        auto_prompt = self._prompt("auto")
        self.assertNotIn("询问（ask）", auto_prompt)
        self.assertNotIn("只读（readonly）", auto_prompt)

    def test_turn_context_mode_wins(self) -> None:
        """daemon 的 per-turn 权限必须进提示，而不是回退进程默认值。"""
        class Context:
            permission_mode = "auto"

        messages = graph._build_messages(
            {"preferences": {}, "todos": [], "facts": [], "history": [],
             "user_input": "hi", "context": Context()}
        )
        self.assertIn("自动（auto）", messages[0]["content"])


if __name__ == "__main__":
    unittest.main()
