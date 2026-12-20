"""进程内 daemon 运行状态标记。

daemon 进程（桌面端）与 CLI 共用 :mod:`agent.config` 读取邮箱配置。读取
路径遇到损坏文件时需要区分两者：daemon 运行时写入通知中心，CLI 只打日志。
本模块只保存一个进程内引用计数，由 daemon 的 lifespan 在启动/退出时维护；
独立于具体路由和 daemon 实例，不依赖环境变量或命令行参数。
"""

from __future__ import annotations

import threading

_LOCK = threading.Lock()
_ACTIVE = 0


def enter_daemon_runtime() -> None:
    """标记当前进程有 daemon 正在运行（允许嵌套，按引用计数）。"""
    global _ACTIVE
    with _LOCK:
        _ACTIVE += 1


def exit_daemon_runtime() -> None:
    """结束一次 daemon 运行标记（不会减到负数）。"""
    global _ACTIVE
    with _LOCK:
        if _ACTIVE > 0:
            _ACTIVE -= 1


def is_daemon_runtime_active() -> bool:
    """返回当前进程内是否有 daemon 正在运行。"""
    with _LOCK:
        return _ACTIVE > 0


__all__ = [
    "enter_daemon_runtime",
    "exit_daemon_runtime",
    "is_daemon_runtime_active",
]
