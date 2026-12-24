"""仓库明文密钥扫描测试（任务书 S4 / B4）。

扫描所有 git 跟踪文件以及未跟踪且未被忽略的文件，发现常见明文密钥形态即失败：
- ``sk-`` 开头的 20+ 位字母数字；
- ``ghp_`` 开头的 30+ 位字母数字；
- ``tvly-`` 开头的 10+ 位字母数字。

已跟踪文件全扫；只有未跟踪文件跳过二进制与大于 1 MB 的文件。
``cli/.env.example`` 里的占位符允许存在，不参与命中判定。
"""

from __future__ import annotations

import re
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
# 允许包含示例占位符的文件（相对仓库根、POSIX 分隔符）。
EXEMPT_PATHS = frozenset({"cli/.env.example"})
# 超过该字节数的文件跳过扫描，避免本机 bench 输出/临时数据拖慢或误报。
MAX_SCAN_BYTES = 1024 * 1024
# 判定二进制文件时检查的文件头长度。
BINARY_PROBE_BYTES = 8192

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai-style-key", re.compile(r"sk-[A-Za-z0-9]{20,}")),
    ("github-pat", re.compile(r"ghp_[A-Za-z0-9]{30,}")),
    ("tavily-key", re.compile(r"tvly-[A-Za-z0-9]{10,}")),
)


def _list_git_files(args: list[str], repo_root: Path) -> list[str]:
    result = subprocess.run(
        ["git", *args, "-z"],
        cwd=str(repo_root),
        check=True,
        capture_output=True,
    )
    raw = result.stdout.decode("utf-8", errors="replace")
    return [item.replace("\\", "/") for item in raw.split("\0") if item]


def list_tracked_files(repo_root: Path = REPO_ROOT) -> list[str]:
    """返回仓库内所有 git 跟踪文件的相对路径（POSIX 分隔符）。"""
    return _list_git_files(["ls-files"], repo_root)


def list_untracked_files(repo_root: Path = REPO_ROOT) -> list[str]:
    """返回未跟踪且未被 .gitignore 忽略的文件的相对路径（POSIX 分隔符）。"""
    return _list_git_files(["ls-files", "--others", "--exclude-standard"], repo_root)


def _mask(match: str) -> str:
    """报告用掩码：只保留前缀与长度，不输出完整密钥。"""
    return f"{match[:4]}…(len={len(match)})"


def scan_repository(repo_root: Path = REPO_ROOT) -> list[str]:
    """扫描受跟踪与未跟踪（未被忽略）文件，返回可读的命中列表（空列表表示通过）。

    已跟踪文件按原基线全扫；只有未跟踪文件跳过 > 1 MB 与二进制文件（B4 的
    跳过规则原本误伤了已跟踪文件，等于放宽了原有测试——第七轮 A3 改回原意）。
    """
    findings: list[str] = []
    tracked = list_tracked_files(repo_root)
    untracked = list_untracked_files(repo_root)
    untracked_set = set(untracked)
    for rel_path in tracked + untracked:
        if rel_path in EXEMPT_PATHS:
            continue
        file_path = repo_root / rel_path
        try:
            data = file_path.read_bytes()
        except OSError:
            continue
        if rel_path in untracked_set:
            if len(data) > MAX_SCAN_BYTES:
                continue
            if b"\0" in data[:BINARY_PROBE_BYTES]:
                continue
        content = data.decode("utf-8", errors="ignore")
        for line_no, line in enumerate(content.splitlines(), start=1):
            for label, pattern in SECRET_PATTERNS:
                for match in pattern.finditer(line):
                    findings.append(
                        f"{rel_path}:{line_no}: {label} {_mask(match.group(0))}"
                    )
    return findings


def _fake_openai_key() -> str:
    """用拼接常量构造假密钥，避免本测试文件自身被扫描命中。"""
    return "sk" + "-" + "A" * 24


def _init_temp_repo(repo_root: Path) -> None:
    subprocess.run(
        ["git", "init", "-q"],
        cwd=str(repo_root),
        check=True,
        capture_output=True,
    )


class NoPlaintextSecretsTests(unittest.TestCase):
    def test_repository_has_no_plaintext_secrets(self) -> None:
        """仓库受跟踪文件不得包含明文 API Key 形态。"""
        findings = scan_repository()
        self.assertEqual(
            findings,
            [],
            "发现疑似明文密钥：\n" + "\n".join(findings),
        )

    def test_scan_detects_untracked_file_with_secret(self) -> None:
        """未跟踪且未被忽略的文件里的假密钥应被扫描发现。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            _init_temp_repo(repo_root)
            (repo_root / "untracked_secret.txt").write_text(
                f"token = {_fake_openai_key()}\n", encoding="utf-8"
            )
            findings = scan_repository(repo_root)
            self.assertEqual(len(findings), 1, findings)
            self.assertIn("untracked_secret.txt:1: openai-style-key", findings[0])

    def test_scan_skips_gitignored_untracked_file(self) -> None:
        """被 .gitignore 忽略的文件不参与扫描。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            _init_temp_repo(repo_root)
            (repo_root / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
            (repo_root / "ignored.txt").write_text(
                f"token = {_fake_openai_key()}\n", encoding="utf-8"
            )
            self.assertEqual(scan_repository(repo_root), [])

    def test_scan_skips_binary_and_large_files(self) -> None:
        """未跟踪的二进制文件与大于 1 MB 的文件跳过扫描（改回原意）。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            _init_temp_repo(repo_root)
            (repo_root / "binary.bin").write_bytes(
                b"\x00\x01" + _fake_openai_key().encode("utf-8") + b"\n"
            )
            (repo_root / "large.log").write_bytes(
                b"x" * (MAX_SCAN_BYTES + 1)
                + f"\n{_fake_openai_key()}\n".encode("utf-8")
            )
            self.assertEqual(scan_repository(repo_root), [])

    def test_scan_detects_tracked_binary_and_large_files(self) -> None:
        """已跟踪的二进制文件与 > 1 MB 文本全扫（跳过规则只用于未跟踪文件）。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo_root = Path(tmp)
            _init_temp_repo(repo_root)
            (repo_root / "binary.bin").write_bytes(
                b"\x00\x01" + _fake_openai_key().encode("utf-8") + b"\n"
            )
            (repo_root / "large.log").write_bytes(
                b"x" * (MAX_SCAN_BYTES + 1)
                + f"\n{_fake_openai_key()}\n".encode("utf-8")
            )
            subprocess.run(
                ["git", "add", "binary.bin", "large.log"],
                cwd=str(repo_root),
                check=True,
                capture_output=True,
            )
            findings = scan_repository(repo_root)
            self.assertEqual(len(findings), 2, findings)
            joined = "\n".join(findings)
            self.assertIn("binary.bin:1: openai-style-key", joined)
            self.assertIn("large.log:2: openai-style-key", joined)


if __name__ == "__main__":
    unittest.main()
