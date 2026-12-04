from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent.project_rules import load_project_rules, rules_prompt_block


class ProjectRulesTests(unittest.TestCase):
    def test_reads_whitelisted_files_and_builds_block(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "AGENTS.md").write_text("rule-a", encoding="utf-8")
            (root / "other.md").write_text("ignored", encoding="utf-8")
            files, warnings = load_project_rules(root)
            self.assertEqual([item["name"] for item in files], ["AGENTS.md"])
            self.assertEqual(warnings, [])
            block = rules_prompt_block(files)
            self.assertIn("[项目规则]", block)
            self.assertIn("rule-a", block)

    def test_missing_files_are_empty(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            files, warnings = load_project_rules(Path(temp))
            self.assertEqual(files, [])
            self.assertEqual(warnings, [])
            self.assertEqual(rules_prompt_block(files), "")

    def test_large_file_is_truncated(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "AGENTS.md").write_text("x" * (64 * 1024 + 10), encoding="utf-8")
            files, warnings = load_project_rules(root)
            self.assertEqual(len(files), 1)
            self.assertEqual(warnings, [])
            self.assertEqual(len(files[0]["content"].encode("utf-8")), 64 * 1024)


if __name__ == "__main__":
    unittest.main()
