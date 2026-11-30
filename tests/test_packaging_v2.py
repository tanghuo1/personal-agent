"""可安装发行版的元数据契约验收。"""

from __future__ import annotations

import tomllib
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class PackagingTests(unittest.TestCase):
    def test_console_script_points_to_main_main(self) -> None:
        """覆盖规格 8.2：安装命令 personal-agent 指向 main:main。"""
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        project = pyproject["project"]
        self.assertEqual(project["name"], "personal-agent-cli")
        self.assertEqual(project["scripts"]["personal-agent"], "main:main")
        self.assertEqual(project["requires-python"], ">=3.11")

    def test_project_dependencies_match_requirements(self) -> None:
        """覆盖规格 8.2：pyproject 与 requirements 使用相同运行依赖。"""
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        project_dependencies = set(pyproject["project"]["dependencies"])
        requirements = {
            line.split("#", 1)[0].strip()
            for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
            if line.split("#", 1)[0].strip()
        }
        self.assertEqual(project_dependencies, requirements)


if __name__ == "__main__":
    unittest.main()
