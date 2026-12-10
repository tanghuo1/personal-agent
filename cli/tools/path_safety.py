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
