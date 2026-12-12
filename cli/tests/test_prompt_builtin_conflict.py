"""提示词模板与内置命令撞名：保留可见性、标记冲突并给 warning。"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent import skills
from cli import commands


class PromptBuiltinConflictTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="agent-prompt-conflict-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)
        (self.root / "memory.md").write_text("# memory\n\n模板正文\n", encoding="utf-8")
        (self.root / "normal.md").write_text("# normal\n\n普通模板\n", encoding="utf-8")

    def scan(self, reserved_names=None) -> skills.PromptScan:
        return skills.scan_prompts(
            roots=[("project", self.root)], reserved_names=reserved_names
        )

    def test_conflict_is_kept_and_warned(self) -> None:
        scan = self.scan(reserved_names={"memory"})
        by_name = {template.name: template for template in scan.templates}

        self.assertTrue(by_name["memory"].conflicts_with_builtin)
        self.assertFalse(by_name["normal"].conflicts_with_builtin)
        self.assertTrue(
            any("内置命令" in message and "memory" in message for message in scan.warnings)
        )
        self.assertFalse(any("normal" in message for message in scan.warnings))

    def test_without_reserved_names_behaviour_is_unchanged(self) -> None:
        scan = self.scan()
        self.assertEqual(scan.warnings, [])
        self.assertTrue(all(not template.conflicts_with_builtin for template in scan.templates))
        self.assertEqual(scan.names(), ["memory", "normal"])
        self.assertIsNotNone(scan.find("normal"))

    def test_reserved_names_are_case_insensitive(self) -> None:
        scan = self.scan(reserved_names={"MEMORY"})
        by_name = {template.name: template for template in scan.templates}
        self.assertTrue(by_name["memory"].conflicts_with_builtin)
        self.assertFalse(by_name["normal"].conflicts_with_builtin)
        self.assertTrue(
            any("内置命令" in message and "memory" in message for message in scan.warnings)
        )

    def test_prompts_command_shows_conflict_marker(self) -> None:
        user_dir = self.root / "user-prompts"
        user_dir.mkdir()
        with (
            mock.patch.object(skills, "project_prompts_dir", return_value=self.root),
            mock.patch.object(skills, "user_prompts_dir", return_value=user_dir),
            mock.patch.object(commands, "sync_completion_entries", return_value=[]),
        ):
            output = commands.cmd_prompts(commands.CommandContext()).output

        self.assertIn("/memory", output)
        self.assertIn("不会生效", output)
        # 内置命令名来自当前 _HANDLERS，运行时求值。
        self.assertIn("memory", commands._builtin_command_names())

    def test_dispatch_still_prefers_builtin_handler(self) -> None:
        sentinel = commands.CommandOutcome(output="builtin-memory")
        ctx = commands.CommandContext()
        with (
            mock.patch.dict(
                commands._HANDLERS,
                {"memory": lambda _ctx, _args: sentinel},
                clear=False,
            ),
            mock.patch.object(
                skills,
                "find_prompt",
                side_effect=AssertionError("内置命令优先，不应读取模板"),
            ),
        ):
            outcome = commands.dispatch("memory", "", ctx)
        self.assertIs(outcome, sentinel)


if __name__ == "__main__":
    unittest.main()
