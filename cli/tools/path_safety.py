"""路径安全检查：识别符号链接与 Windows 重解析点（junction）。"""

from __future__ import annotations

import os
import stat
from pathlib import Path


def is_link_like(path: Path) -> bool:
    """判断路径是否为符号链接或 Windows 重解析点（junction）。

    只检查路径本身，不跟随链接；路径不存在时返回 False。
    """
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attributes & reparse_flag)


def canonical(path: Path) -> Path:
    """仅用于比较和显示：展开 8.3 短名、统一大小写分隔符。

    **不要**用于 containment 判定——那会把 junction / 符号链接展开后
    绕过 ``is_link_like`` 的逐段检查。安全检查仍走原字面路径。
    """
    try:
        return Path(os.path.realpath(path))
    except OSError:
        return Path(os.path.abspath(path))


def display_relative(path: Path, base: Path) -> str:
    """相对 base 的 posix 路径；不在 base 下则返回 canonical 绝对路径字符串。

    两边先 ``canonical()``：Windows 临时目录可能是 8.3 短名
    （``C:\\Users\\RUNNER~1\\...``），而 ``Path.resolve()`` 会展开成长名，
    不统一会 ``relative_to`` 失败。
    """
    p, b = canonical(path), canonical(base)
    try:
        return p.relative_to(b).as_posix()
    except ValueError:
        return str(p)
