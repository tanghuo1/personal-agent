"""C5：docs/DAILY-USE.md 里提到的斜杠命令与仓库内文件必须真实存在。"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DAILY_USE = REPO_ROOT / "docs" / "DAILY-USE.md"

# 行内反引号代码：`/undo`、`docs/tool-capabilities.md` 等
_INLINE_CODE = re.compile(r"`([^`\n]+)`")
# 斜杠命令：前面不能是词字符、点、斜杠或连字符（排除路径片段）
_SLASH_COMMAND = re.compile(r"(?<![\w./-])/([a-z][a-z0-9_-]*)")


class DailyUseDocTest(unittest.TestCase):
    def test_daily_use_doc_commands_and_files_exist(self) -> None:
        self.assertTrue(DAILY_USE.is_file(), f"缺少 {DAILY_USE}")
        text = DAILY_USE.read_text(encoding="utf-8")

        from agent.commands_core import COMMANDS

        command_names = {item.name for item in COMMANDS}
        mentioned_commands = {m.group(1) for m in _SLASH_COMMAND.finditer(text)}
        self.assertTrue(mentioned_commands, "DAILY-USE.md 至少应提到一个斜杠命令")
        unknown_commands = sorted(mentioned_commands - command_names)
        self.assertEqual(
            unknown_commands,
            [],
            f"DAILY-USE.md 提到了未注册的斜杠命令：{unknown_commands}",
        )

        repo_files: set[str] = set()
        for token in _INLINE_CODE.findall(text):
            token = token.strip()
            if not token or " " in token or token.startswith("/"):
                continue
            if "/" in token or token.endswith((".md", ".py", ".json")):
                repo_files.add(token.rstrip("/"))
        self.assertTrue(repo_files, "DAILY-USE.md 至少应提到一个仓库内文件")
        missing = sorted(name for name in repo_files if not (REPO_ROOT / name).exists())
        self.assertEqual(
            missing,
            [],
            f"DAILY-USE.md 提到的仓库内文件不存在：{missing}",
        )
