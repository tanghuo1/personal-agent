"""daemon 版本号来源（``/api/health`` 的 version 字段）。"""

from __future__ import annotations

import importlib.metadata
import logging

logger = logging.getLogger("daemon.server")


def _package_version() -> str:
    """安装版本；源码态未安装元数据时给一个稳定的非空值。"""
    try:
        return importlib.metadata.version("personal-agent-cli")
    except Exception:  # noqa: BLE001 - version metadata damage must not break serve
        logger.exception("读取安装版本失败，回退 0.0.0")
        return "0.0.0"


#: /api/health 的版本字段；在导入时读取一次，请求路径不做文件/网络 I/O。
DAEMON_VERSION = _package_version()
