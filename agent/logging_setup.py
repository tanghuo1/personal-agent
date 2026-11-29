"""日志初始化（规格 3.1.7）。

日志同时写入 ``data/agent.log`` 与控制台，记录时间、模块、级别与消息。
不得记录完整 API Key；如需在日志中展示密钥，请使用 :func:`mask_secret`。
"""

from __future__ import annotations

import logging

from . import config

LOG_FORMAT = "%(asctime)s | %(levelname)s | %(name)s | %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

_INITIALIZED = False


def setup_logging(level: int = logging.INFO) -> logging.Logger:
    """初始化根日志器：控制台 + 文件双输出。

    重复调用只生效一次，避免重复挂载 handler。文件创建失败时降级为仅控制台。
    """
    global _INITIALIZED
    logger = logging.getLogger("agent")
    if _INITIALIZED:
        return logger

    root = logging.getLogger()
    root.setLevel(level)
    formatter = logging.Formatter(LOG_FORMAT, datefmt=DATE_FORMAT)

    console = logging.StreamHandler()
    console.setFormatter(formatter)
    root.addHandler(console)

    try:
        settings = config.get_settings()
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(settings.log_file, encoding="utf-8")
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
    except Exception:  # 例如目录无写权限：降级为控制台输出
        logger.warning("无法写入日志文件，已降级为仅控制台输出", exc_info=True)

    _INITIALIZED = True
    return logger


def get_logger(name: str = "agent") -> logging.Logger:
    """获取带项目前缀的日志器。"""
    return logging.getLogger(name)


def mask_secret(value: str | None) -> str:
    """掩码展示密钥，确保日志中不出现完整 Key。"""
    if not value:
        return "<未配置>"
    if len(value) <= 8:
        return "***"
    return f"{value[:3]}***{value[-4:]}"