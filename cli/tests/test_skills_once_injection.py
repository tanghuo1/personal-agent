"""一次性技能正文在同一轮内只注入一次。

回归背景：同一轮里模型可能多次调用工具，每次都会重建系统提示；一次性技能
只能在第一次 ``prompt_additions()`` 里带正文，后续调用只保留 ``[可用技能]``。
"""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest import mock

from agent import skills


def _scan(*entries: skills.Skill) -> skills.SkillScan:
    return skills.SkillScan(skills=list(entries))


class OnceSkillInjectionTests(unittest.TestCase):
    def setUp(self) -> None:
        # 一次性技能是模块级状态，先清空以免与其它测试串味。
        skills.clear_staged_skill()
        self.addCleanup(skills.clear_staged_skill)
        self.demo = skills.Skill(
            name="demo",
            description="演示技能",
            body="步骤一：读取输入\n步骤二：输出结果",
            path=Path("skills/demo/SKILL.md"),
            source="project",
        )

    def _additions(self) -> str:
        with mock.patch("agent.skills.scan_skills", return_value=_scan(self.demo)):
            return skills.prompt_additions()

    def test_body_injected_only_once_per_round(self) -> None:
        """同一轮 4 次重建系统提示：正文只出现一次，可用技能段每次都在。"""
        skills.stage_skill(self.demo)

        outputs = [self._additions() for _ in range(4)]

        for output in outputs:
            self.assertIn("[可用技能]", output)
            self.assertIn("- demo：演示技能", output)
        self.assertEqual(
            sum("[已加载技能 demo]" in output for output in outputs),
            1,
            "一次性技能标题被重复注入",
        )
        self.assertEqual(
            sum("步骤一：读取输入" in output for output in outputs),
            1,
            "一次性技能正文被重复注入",
        )
        # 已取用但尚未清空：下一行输入之前名字仍可见。
        self.assertEqual(skills.pending_skill_name(), "demo")

    def test_next_input_clears_used_skill_and_body(self) -> None:
        """下一行输入结算后，正文不再出现，但可用技能段仍在。"""
        skills.stage_skill(self.demo)
        first = self._additions()
        self.assertIn("步骤一：读取输入", first)

        skills.begin_input_line()

        self.assertIsNone(skills.pending_skill_name())
        again = self._additions()
        self.assertNotIn("[已加载技能 demo]", again)
        self.assertNotIn("步骤一：读取输入", again)
        self.assertIn("[可用技能]", again)

    def test_unused_staged_skill_survives_next_input(self) -> None:
        """只安排、尚未取用的一次性技能不能在下一行输入时丢失。"""
        skills.stage_skill(self.demo)

        skills.begin_input_line()

        self.assertEqual(skills.pending_skill_name(), "demo")
        output = self._additions()
        self.assertIn("[已加载技能 demo]", output)
        self.assertIn("步骤一：读取输入", output)

    def test_no_skills_returns_empty(self) -> None:
        """没有可用技能、也没有待注入技能时仍返回空串。"""
        with mock.patch("agent.skills.scan_skills", return_value=_scan()):
            self.assertEqual(skills.prompt_additions(), "")


if __name__ == "__main__":
    unittest.main()