"""技能提示护栏：系统提示里只允许使用实际列出的技能。"""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest import mock

from agent import skills


def _scan(*names: str) -> skills.SkillScan:
    return skills.SkillScan(
        skills=[
            skills.Skill(
                name=name,
                description=f"{name} 的描述",
                body="技能正文",
                path=Path(f"skills/{name}/SKILL.md"),
                source="project",
            )
            for name in names
        ]
    )


class SkillsPromptGuardrailTests(unittest.TestCase):
    def setUp(self) -> None:
        # 一次性技能是模块级状态，先清空以免其它测试串味。
        skills.clear_staged_skill()
        self.addCleanup(skills.clear_staged_skill)

    def test_constraint_and_skill_names_share_the_block(self) -> None:
        with mock.patch("agent.skills.scan_skills", return_value=_scan("demo")):
            text = skills.prompt_additions()

        self.assertIn("[可用技能]", text)
        self.assertIn("- demo：demo 的描述", text)
        # 约束必须出现在技能列表之后（措辞是“上面出现的技能”）。
        self.assertLess(text.index("- demo：demo 的描述"), text.index("只列上面出现的技能"))
        self.assertIn("不要补充、猜测或编造", text)
        self.assertIn("没有匹配的技能时", text)
        self.assertIn("按普通工具完成任务", text)

    def test_no_skills_keeps_the_empty_string_contract(self) -> None:
        with mock.patch("agent.skills.scan_skills", return_value=_scan()):
            self.assertEqual(skills.prompt_additions(), "")

    def test_hidden_skills_note_keeps_the_constraint(self) -> None:
        limit = skills._MAX_SKILLS_IN_PROMPT
        names = [f"skill-{index:02d}" for index in range(limit + 2)]
        with mock.patch("agent.skills.scan_skills", return_value=_scan(*names)):
            text = skills.prompt_additions()

        self.assertIn("另有 2 个技能未列出", text)
        self.assertIn("只列上面出现的技能", text)
        self.assertIn("不要补充、猜测或编造", text)
        listed = [
            line for line in text.splitlines() if line.startswith("- skill-")
        ]
        self.assertEqual(len(listed), limit)

    def test_exactly_the_limit_has_no_hidden_note(self) -> None:
        limit = skills._MAX_SKILLS_IN_PROMPT
        names = [f"skill-{index:02d}" for index in range(limit)]
        with mock.patch("agent.skills.scan_skills", return_value=_scan(*names)):
            text = skills.prompt_additions()

        self.assertNotIn("另有", text)
        self.assertIn("只列上面出现的技能", text)


if __name__ == "__main__":
    unittest.main()
