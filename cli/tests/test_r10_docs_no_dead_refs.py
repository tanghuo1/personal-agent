"""R10：已删除脚本的文档引用必须清理干净。

扫描仓库根目录的 ``*.md`` 与 ``cli/README.md``，不得出现已删除的
``scripts/e2e_offline.py``（用 ``cli/tests/e2e/daily_drill.py`` 代替）。
``docs/acceptance-*.md`` 属历史记录，不在扫描范围内。
"""

from __future__ import annotations

import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


class DocsNoDeadScriptRefTests(unittest.TestCase):
    """根目录 *.md 与 cli/README.md 不得再提 e2e_offline。"""

    def test_no_e2e_offline_reference_in_current_docs(self) -> None:
        files = sorted(REPO_ROOT.glob("*.md"))
        cli_readme = REPO_ROOT / "cli" / "README.md"
        if cli_readme.exists():
            files.append(cli_readme)
        self.assertTrue(files, "没有找到要扫描的文档")
        offenders: list[str] = []
        for path in files:
            text = path.read_text(encoding="utf-8", errors="ignore")
            if "e2e_offline" in text:
                offenders.append(path.relative_to(REPO_ROOT).as_posix())
        self.assertEqual(
            offenders,
            [],
            "这些文档还在引用已删除的 scripts/e2e_offline.py：\n  "
            + "\n  ".join(offenders),
        )

    def test_readme_points_to_daily_drill(self) -> None:
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("cli/tests/e2e/daily_drill.py", readme)
        self.assertNotIn("1078 项", readme)


if __name__ == "__main__":
    unittest.main()
