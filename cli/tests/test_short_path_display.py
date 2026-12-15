"""S0 回归：Windows 8.3 短名目录作为工作区时，路径显示与 glob 过滤必须正确。

CI 上 Windows runner 的临时目录是 ``C:\\Users\\RUNNER~1\\...``（8.3 短名），
而 ``Path.resolve()`` 会展开成 ``runneradmin`` 长名。修复前
``file_path.relative_to(root)`` 两边不一致直接抛 ValueError，
导致 grep 返回绝对路径、glob 按绝对路径匹配失效。

Windows 上用 ``GetShortPathNameW`` 取真实的短名目录当工作区；
非 Windows 用符号链接目录制造「两个名字指向同一目录」的等价场景。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import batch_tools
from tools.path_safety import canonical, display_relative

IS_WINDOWS = sys.platform == "win32"


def _short_name(path: Path) -> Path:
    """Windows：返回 path 的 8.3 短名形式；其它平台原样返回。"""
    if not IS_WINDOWS:
        return path
    import ctypes
    from ctypes import wintypes

    buf = ctypes.create_unicode_buffer(1024)
    n = ctypes.windll.kernel32.GetShortPathNameW(
        str(path), buf, len(buf)
    )
    if n == 0 or n >= len(buf):
        return path
    return Path(buf.value)


class _AliasedDir:
    """给同一个目录准备两个「写法不同」的路径。

    Windows 用 8.3 短名；其它平台用指向同一目录的符号链接。
    若系统不支持（例如没开 8.3 或没法建符号链接），``alias is None``，
    对应测试跳过。
    """

    def __init__(self) -> None:
        self.real = Path(tempfile.mkdtemp(prefix="pa-short-")).resolve()
        self.alias: Path | None = None
        if IS_WINDOWS:
            short = _short_name(self.real)
            # 短名必须和长名确实不同，否则这台机器没开 8.3，测不出问题
            if str(short).lower() != str(self.real).lower():
                self.alias = short
        else:
            link = self.real.parent / (self.real.name + "-link")
            try:
                os.symlink(self.real, link, target_is_directory=True)
                self.alias = link
            except (OSError, NotImplementedError):
                self.alias = None
        self._link = (
            self.alias
            if (not IS_WINDOWS and self.alias is not None)
            else None
        )

    def cleanup(self) -> None:
        import shutil

        if self._link is not None:
            try:
                os.unlink(self._link)
            except OSError:
                pass
        shutil.rmtree(self.real, ignore_errors=True)


class ShortPathDisplayTests(unittest.TestCase):
    """``display_relative`` / ``canonical`` 本身。"""

    def test_display_relative_accepts_mixed_long_and_short(self) -> None:
        d = _AliasedDir()
        self.addCleanup(d.cleanup)
        if d.alias is None:
            self.skipTest("本机无法构造别名目录（8.3 短名或符号链接不可用）")
        child = d.real / "a.txt"
        child.write_text("x", encoding="utf-8")
        # 一边短名、一边长名，修复前会 relative_to 失败
        self.assertEqual(display_relative(child, d.alias), "a.txt")
        self.assertEqual(display_relative(d.alias / "a.txt", d.real), "a.txt")

    def test_display_relative_outside_base_returns_absolute(self) -> None:
        d = _AliasedDir()
        self.addCleanup(d.cleanup)
        other = Path(tempfile.mkdtemp(prefix="pa-other-")).resolve()
        self.addCleanup(lambda: os.rmdir(other))
        result = display_relative(other, d.real)
        self.assertTrue(Path(result).is_absolute())
        self.assertEqual(canonical(Path(result)), canonical(other))


@unittest.skipUnless(IS_WINDOWS, "8.3 短名只在 Windows 上存在")
class BatchToolsShortWorkspaceTests(unittest.TestCase):
    """以 8.3 短名目录为工作区跑 grep / read_many，断言返回相对路径。"""

    def setUp(self) -> None:
        d = _AliasedDir()
        self.addCleanup(d.cleanup)
        if d.alias is None:
            self.skipTest("本机临时目录没有生成 8.3 短名（未启用 8.3）")
        self.ws = d.alias  # 工作区用短名——和 CI 上的情形一致
        (d.real / "alpha.py").write_text("needle here\n", encoding="utf-8")
        sub = d.real / "sub"
        sub.mkdir()
        (sub / "beta.py").write_text("needle deep\n", encoding="utf-8")
        (sub / "gamma.txt").write_text("needle txt\n", encoding="utf-8")
        # workspace_base 决定显示用的基准；_resolve_in_root 读的是
        # file_tools._workspace_root，两者都要指向短名工作区，才能复现
        # 「工作区是短名、resolve() 展开成长名」的不一致。
        from tools import file_tools

        for obj, name in (
            (batch_tools._config, "workspace_base"),
            (file_tools, "_workspace_root"),
        ):
            p = patch.object(obj, name, return_value=self.ws)
            p.start()
            self.addCleanup(p.stop)

    def test_grep_returns_paths_relative_to_short_workspace(self) -> None:
        result = batch_tools.grep_files({"pattern": "needle", "root": "."})
        self.assertTrue(result.get("ok"), result)
        paths = [m["file"] for m in result["data"]["matches"]]
        self.assertEqual(
            sorted(paths), ["alpha.py", "sub/beta.py", "sub/gamma.txt"]
        )
        for p in paths:
            self.assertFalse(Path(p).is_absolute(), p)

    def test_grep_glob_filters_on_relative_path(self) -> None:
        result = batch_tools.grep_files(
            {"pattern": "needle", "root": ".", "glob": "*.py"}
        )
        self.assertTrue(result.get("ok"), result)
        paths = sorted(m["file"] for m in result["data"]["matches"])
        # glob 只按相对路径匹配：修复前路径是绝对路径，*.py 匹配不到
        self.assertEqual(paths, ["alpha.py", "sub/beta.py"])

    def test_read_many_returns_relative_paths(self) -> None:
        result = batch_tools.read_many(
            {"paths": ["alpha.py", "sub/beta.py"]}
        )
        self.assertTrue(result.get("ok"), result)
        # read_many 的 path 按设计返回绝对路径；相对路径在 relativePath。
        # CI 上失败的是相对路径算不出来（短名/长名不一致），断言这个。
        by_rel = {i["relativePath"]: i for i in result["data"]["files"]}
        self.assertEqual(sorted(by_rel), ["alpha.py", "sub/beta.py"])


if __name__ == "__main__":
    unittest.main()
