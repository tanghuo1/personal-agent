"""路径安全检查：识别符号链接与 Windows 重解析点（junction）。"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

# A5：开头盘符（如 C:/ 或 C:\）里的冒号是唯一允许的冒号。
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:[\\/]")


def colon_path_error(raw_path: str) -> str | None:
    """路径含非法冒号（NTFS 数据流，如 ``AGENTS.md::$DATA``）时返回错误说明。

    不分平台拒绝：唯一例外是开头盘符里的冒号（``^[A-Za-z]:[\\/]``，按字符串
    正则判断，不用 ``Path.is_absolute()``，后者在 Linux 上不认 ``C:/``）。
    """
    remainder = raw_path
    match = _DRIVE_PREFIX_RE.match(remainder)
    if match is not None:
        remainder = remainder[match.end() :]
    if ":" in remainder:
        return "路径包含非法冒号（NTFS 数据流），拒绝操作"
    return None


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
