"""仓库明文密钥扫描测试（任务书 S4）。

扫描所有 git 跟踪文件，发现常见明文密钥形态即失败：
- ``sk-`` 开头的 20+ 位字母数字；
- ``ghp_`` 开头的 30+ 位字母数字；
- ``tvly-`` 开头的 10+ 位字母数字。

``cli/.env.example`` 里的占位符允许存在，不参与命中判定。
"""

from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
# 允许包含示例占位符的文件（相对仓库根、POSIX 分隔符）。
EXEMPT_PATHS = frozenset({"cli/.env.example"})

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai-style-key", re.compile(r"sk-[A-Za-z0-9]{20,}")),
    ("github-pat", re.compile(r"ghp_[A-Za-z0-9]{30,}")),
    ("tavily-key", re.compile(r"tvly-[A-Za-z0-9]{10,}")),
)


def list_tracked_files(repo_root: Path = REPO_ROOT) -> list[str]:
    """返回仓库内所有 git 跟踪文件的相对路径（POSIX 分隔符）。"""
    result = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=str(repo_root),
        check=True,
        capture_output=True,
    )
    raw = result.stdout.decode("utf-8", errors="replace")
    return [item.replace("\\", "/") for item in raw.split("\0") if item]


def _mask(match: str) -> str:
    """报告用掩码：只保留前缀与长度，不输出完整密钥。"""
    return f"{match[:4]}…(len={len(match)})"


def scan_repository(repo_root: Path = REPO_ROOT) -> list[str]:
    """扫描所有受跟踪文件，返回可读的命中列表（空列表表示通过）。"""
    findings: list[str] = []
    for rel_path in list_tracked_files(repo_root):
        if rel_path in EXEMPT_PATHS:
            continue
        file_path = repo_root / rel_path
        try:
            content = file_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for line_no, line in enumerate(content.splitlines(), start=1):
            for label, pattern in SECRET_PATTERNS:
                for match in pattern.finditer(line):
                    findings.append(
                        f"{rel_path}:{line_no}: {label} {_mask(match.group(0))}"
                    )
    return findings


class NoPlaintextSecretsTests(unittest.TestCase):
    def test_repository_has_no_plaintext_secrets(self) -> None:
        """仓库受跟踪文件不得包含明文 API Key 形态。"""
        findings = scan_repository()
        self.assertEqual(
            findings,
            [],
            "发现疑似明文密钥：\n" + "\n".join(findings),
        )


if __name__ == "__main__":
    unittest.main()
