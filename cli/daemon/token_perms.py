"""L6 token 文件权限：Windows 上用 ``icacls`` 去掉继承并只授权当前用户。

非 Windows 直接跳过；调用失败只记 WARNING 并返回 False，绝不让启动崩溃。
"""

from __future__ import annotations

import getpass
import logging
import os
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

# 测试可 patch 此开关；非 Windows 平台天然为 False。
IS_WINDOWS = os.name == "nt"


def current_user() -> str:
    """取当前登录用户名（优先环境变量，兜底 getpass）。"""
    for name in ("USERNAME", "USER"):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    try:
        return str(getpass.getuser() or "").strip()
    except Exception:  # noqa: BLE001 - 取不到用户名时按空处理
        return ""


def restrict_token_file(
    path: str | Path,
    *,
    user: str | None = None,
    timeout: float = 10.0,
) -> bool:
    """Windows 上把 token 文件 ACL 收紧为仅当前用户可访问。

    - 非 Windows：直接返回 False（不调用任何命令）；
    - Windows：``icacls <path> /inheritance:r /grant:r <user>:F``；
    - 命令缺失、超时、非零退出：记 WARNING，返回 False，不抛异常。
    """
    if not IS_WINDOWS:
        return False
    target = str(Path(path))
    account = (user if user is not None else current_user()).strip()
    if not account:
        logger.warning("无法确定当前用户，跳过 token 文件权限收紧：%s", target)
        return False
    command = [
        "icacls",
        target,
        "/inheritance:r",
        "/grant:r",
        f"{account}:F",
    ]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001 - icacls 不可用/超时只警告
        logger.warning("收紧 token 文件权限失败（已忽略）：%s（%s）", target, exc)
        return False
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        logger.warning(
            "收紧 token 文件权限失败（icacls 退出码 %s，已忽略）：%s %s",
            completed.returncode,
            target,
            detail,
        )
        return False
    return True


__all__ = ["IS_WINDOWS", "current_user", "restrict_token_file"]
