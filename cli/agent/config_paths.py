"""运行期路径基础函数（由 :mod:`agent.config` 集中 re-export）。"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

logger = logging.getLogger("agent.config")

APP_NAME = "personal-agent"


def is_frozen() -> bool:
    """当前是否运行在 PyInstaller 打包产物中。

    参数：无。
    返回：``sys.frozen`` 为真（打包态）时返回 True。
    """
    return bool(getattr(sys, "frozen", False))


def app_data_dir() -> Path:
    """返回应用数据目录：Windows 为 ``%APPDATA%\\personal-agent``。

    参数：无。
    返回：应用数据目录路径（非 Windows 回退到 ``~/.local/share/personal-agent``；
          连用户目录都拿不到时退到当前工作目录下的同名目录，保证不抛异常）。
    """
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        return Path(appdata) / APP_NAME
    try:
        home = Path.home()
    except RuntimeError:
        # 环境变量被清空（测试里常见）时 Path.home() 会抛错；退化到工作目录。
        return Path.cwd() / APP_NAME
    return home / ".local" / "share" / APP_NAME


def install_root() -> Path:
    """返回打包态的安装根目录：exe 所在目录。

    onedir 布局下即 ``dist/personal-agent/``；仓库的 ``skills/`` 与 ``prompts/``
    由 ``scripts/build_exe.py`` 复制到这里随包分发，项目根因而回到安装目录，
    项目技能根与用户技能根不再重合。

    参数：无。
    返回：安装目录路径；拿不到 ``sys.executable`` 或解析失败时退回应用数据目录
          （只读资源于是落在用户目录，行为与旧版一致，不抛异常）。
    """
    executable = str(getattr(sys, "executable", "") or "").strip()
    if not executable:
        return app_data_dir()
    try:
        return Path(executable).resolve().parent
    except (OSError, RuntimeError):  # pragma: no cover - 异常路径兜底
        return app_data_dir()


