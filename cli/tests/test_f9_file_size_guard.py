"""F9：非测试源码文件单文件不超过 800 行。

扫描仓库里的非测试 ``.py / .ts / .tsx``；任何文件超过 800 行且不在
``ALLOWLIST`` 里即失败。``BASELINE_ALLOWLIST`` 是 F9 开始时的快照，
允许清单只能减不能增（``ALLOWLIST`` 必须是它的子集）。
"""

from __future__ import annotations

import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MAX_LINES = 800

_SKIP_DIR_PARTS = (
    ".venv",
    "node_modules",
    "dist",
    "build",
    "release",
    ".git",
    "__pycache__",
)

# F9 开始时的允许清单（快照，只减不增）。
BASELINE_ALLOWLIST = frozenset(
    {
        "desktop/web/src/OpsDrawer.tsx",
        "cli/daemon/server.py",
        "cli/cli/app.py",
        "cli/tools/browser_tool.py",
        "cli/cli/commands.py",
        "desktop/web/src/App.tsx",
        "desktop/web/src/ops.ts",
        "cli/tools/mail_tools.py",
        "cli/cli/render.py",
        "cli/agent/graph.py",
        "cli/tools/ooxml_tool.py",
        "cli/agent/config.py",
        "cli/agent/skills.py",
        "cli/daemon/store.py",
        "cli/tools/patch_tool.py",
        "cli/cli/completion.py",
        "cli/agent/llm.py",
        "cli/agent/mcp_bridge.py",
        "cli/tools/attachment_tool.py",
        "cli/tools/calendar_tools.py",
        "desktop/web/src/state.ts",
        "cli/agent/provider.py",
        "cli/daemon/runtime.py",
        "scripts/task_bench.py",
        "cli/tests/e2e/daily_drill.py",
        "cli/agent/file_history.py",
        "cli/agent/memory/facts.py",
        "scripts/redteam_drill.py",
        "cli/tools/registry.py",
        "cli/tools/web_tools.py",
        "scripts/build_desktop.py",
    }
)

# 当前允许清单：F9 拆完后应为空。
ALLOWLIST: frozenset[str] = BASELINE_ALLOWLIST - {
    "desktop/web/src/OpsDrawer.tsx",
    "desktop/web/src/App.tsx",
    "desktop/web/src/ops.ts",
    "desktop/web/src/state.ts",
    "cli/tools/browser_tool.py",
    "cli/tools/mail_tools.py",
    "cli/tools/ooxml_tool.py",
    "cli/tools/patch_tool.py",
    "cli/tools/attachment_tool.py",
    "cli/tools/calendar_tools.py",
    "cli/tools/registry.py",
    "cli/tools/web_tools.py",
    "cli/cli/app.py",
    "cli/cli/render.py",
    "cli/cli/completion.py",
    "scripts/task_bench.py",
    "scripts/redteam_drill.py",
    "scripts/build_desktop.py",
    "cli/tests/e2e/daily_drill.py",
}


def _is_test_file(path: Path) -> bool:
    name = path.name
    return (
        name.startswith("test_")
        or name.endswith(".test.ts")
        or name.endswith(".test.tsx")
    )


def _iter_sources() -> list[Path]:
    found: list[Path] = []
    for suffix in ("*.py", "*.ts", "*.tsx"):
        for path in REPO_ROOT.rglob(suffix):
            rel = path.relative_to(REPO_ROOT)
            if any(part in _SKIP_DIR_PARTS for part in rel.parts):
                continue
            if _is_test_file(path):
                continue
            found.append(path)
    return found


def _line_count(path: Path) -> int:
    with path.open("rb") as handle:
        return sum(1 for _ in handle)


class FileSizeGuardTests(unittest.TestCase):
    def test_no_file_over_limit_outside_allowlist(self) -> None:
        offenders = []
        for path in _iter_sources():
            rel = path.relative_to(REPO_ROOT).as_posix()
            if rel in ALLOWLIST:
                continue
            n = _line_count(path)
            if n > MAX_LINES:
                offenders.append(f"{rel}: {n}")
        self.assertEqual(
            offenders,
            [],
            "非测试源码文件超过 800 行，请拆分或加入 F9 允许清单（只能减不能增）：\n  "
            + "\n  ".join(sorted(offenders)),
        )

    def test_allowlist_only_shrinks(self) -> None:
        extra = ALLOWLIST - BASELINE_ALLOWLIST
        self.assertEqual(extra, set(), f"允许清单不能新增：{sorted(extra)}")

    def test_allowlist_has_no_stale_entries(self) -> None:
        stale = []
        for rel in sorted(ALLOWLIST):
            path = REPO_ROOT / rel
            if not path.is_file() or _line_count(path) <= MAX_LINES:
                stale.append(rel)
        self.assertEqual(
            stale,
            [],
            "这些文件已 <= 800 行，请从 F9 允许清单移除：\n  " + "\n  ".join(stale),
        )


if __name__ == "__main__":
    unittest.main()
