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


def workspace_base_path(fallback_root: Path | None = None) -> Path:
    """返回相对路径与默认落盘目录的基准：真实工作目录。

    全盘模式（``AGENT_WORKSPACE=*``）下 ``config.workspace_root()`` 会放大到
    盘符根，只用于边界检查；相对路径、默认落盘目录与展示路径必须拼在
    ``config.workspace_base()`` 上，否则会落到盘符根。受限模式下两者相同。

    参数：fallback_root 为调用方解析出的安全根（通常是模块自己的
    ``_workspace_root()``），在受限模式或配置不可用时兜底。
    返回：解析后的绝对路径；任何异常都退回可用目录，不抛错。
    """
    base: Path | None = None
    try:
        from agent import config as _config

        if _config.workspace_unrestricted():
            candidate = _config.workspace_base()
            if isinstance(candidate, Path) and candidate.is_absolute():
                base = candidate
    except (AttributeError, OSError, RuntimeError):
        base = None
    if base is None:
        base = Path(fallback_root) if fallback_root is not None else Path.cwd()
    try:
        if base.is_absolute():
            return base.resolve()
    except (OSError, RuntimeError):
        pass
    return base


def join_workspace_base(
    raw_path: str | os.PathLike[str], fallback_root: Path | None = None
) -> Path:
    """把用户路径拼到真实工作目录上：相对路径以 ``workspace_base_path()`` 为基准。

    绝对路径原样返回。本函数只管「相对路径落到哪」，不做边界/链接检查——
    边界检查仍由调用方用 ``workspace_root()`` 完成。
    """
    path = Path(raw_path)
    if path.is_absolute():
        return path
    return workspace_base_path(fallback_root) / path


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
