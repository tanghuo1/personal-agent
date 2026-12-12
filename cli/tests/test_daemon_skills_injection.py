"""daemon 启动路径安装技能提示钩子，上下文快照能报告 skills 占用。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agent import context_audit, graph, skills
from daemon.server import install_skills_prompt_hook


def _skill_scan() -> skills.SkillScan:
    return skills.SkillScan(
        skills=[
            skills.Skill(
                name="demo",
                description="演示技能",
                body="技能正文",
                path=Path("skills/demo/SKILL.md"),
                source="project",
            )
        ]
    )


class DaemonSkillsHookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="personal-agent-skills-hook-")
        self.addCleanup(self.temp.cleanup)
        environment = mock.patch.dict(os.environ, {"DATA_DIR": self.temp.name})
        environment.start()
        self.addCleanup(environment.stop)
        skills.install_system_prompt_hook()
        self.addCleanup(skills.install_system_prompt_hook)

    def test_daemon_startup_installs_hook(self) -> None:
        self.assertTrue(skills.uninstall_system_prompt_hook())
        self.assertFalse(skills.system_prompt_hook_installed())
        self.assertTrue(install_skills_prompt_hook())
        self.assertTrue(skills.system_prompt_hook_installed())

    def test_hook_appends_skills_block_to_system_prompt(self) -> None:
        install_skills_prompt_hook()
        with mock.patch("agent.skills.scan_skills", return_value=_skill_scan()):
            prompt = graph._build_system_prompt({}, [], [])
        self.assertIn("[可用技能]", prompt)
        self.assertIn("- demo：演示技能", prompt)

    def test_context_snapshot_counts_the_injected_skills_section(self) -> None:
        install_skills_prompt_hook()
        with mock.patch("agent.skills.scan_skills", return_value=_skill_scan()):
            prompt = graph._build_system_prompt({}, [], [])
            recorders: list[dict] = []
            state = {
                "user_input": "你有哪些技能",
                "history": [],
                "preferences": {},
                "todos": [],
                "facts": [],
                "active_model": "test-model",
                "pending_tool_calls": [],
                "tool_results": [],
                "error": None,
                "mode": "normal",
                "stream": False,
                "callbacks": {"on_context": recorders.append},
            }
            with mock.patch(
                "agent.llm.chat",
                return_value=SimpleNamespace(content="我有 demo 技能。", tool_calls=None),
            ):
                out = graph.model_node(state)

        self.assertEqual(out["reply"], "我有 demo 技能。")
        self.assertTrue(recorders, "model_node 没有发出 context 快照")
        self.assertGreater(recorders[-1]["categories"]["skills"], 0)
        # skills 已并入 system，不重复计入 total。
        self.assertEqual(
            recorders[-1]["totalEstimated"],
            recorders[-1]["categories"]["system"]
            + recorders[-1]["categories"]["messages"]
            + recorders[-1]["categories"]["tools"],
        )

    def test_diagnostics_reports_hook_state(self) -> None:
        from agent.diagnostics import _skills_injected_check

        skills.install_system_prompt_hook()
        self.assertEqual(_skills_injected_check()["status"], "ok")
        self.assertTrue(skills.uninstall_system_prompt_hook())
        self.assertFalse(_skills_injected_check()["detail"]["installed"])
        self.assertEqual(_skills_injected_check()["status"], "warn")

    def test_context_audit_without_marker_keeps_skills_zero(self) -> None:
        snapshot = context_audit.build_context_snapshot(
            [{"role": "system", "content": "普通系统提示"}], None
        )
        self.assertEqual(snapshot["categories"]["skills"], 0)


if __name__ == "__main__":
    unittest.main()
