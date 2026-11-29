"""日志初始化（规格 3.1.7 / 3.4.2）。

日志同时写入 ``data/agent.log`` 与控制台，记录时间、模块、级别与消息。
级别约定：INFO=对话/模型/工具/记忆读写，WARNING=降级处理，ERROR=异常原因。
不得记录完整 API Key 或完整消息内容；如需展示密钥请使用 :func:`mask_secret`。
"""

from __future__ import annotations

import logging

from . import config

LOG_FORMAT = "%(asctime)s | %(levelname)s | %(name)s | %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "WARN": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}

_INITIALIZED = False


def resolve_level(level: int | str | None) -> int:
    """把配置中的日志级别解析为 ``logging`` 常量；非法值回退 INFO。"""
    if isinstance(level, int):
        return level
    if isinstance(level, str):
        resolved = _LEVELS.get(level.strip().upper())
        if resolved is not None:
            return resolved
        logging.getLogger(__name__).warning("未知 LOG_LEVEL=%r，回退 INFO", level)
    return logging.INFO


def setup_logging(level: int | str | None = None) -> logging.Logger:
    """初始化根日志器：控制台 + 文件双输出。

    参数：
        level: 日志级别（int 或 DEBUG/INFO/WARNING/ERROR）；``None`` 时读取
            ``config.get_settings().log_level``（环境变量 ``LOG_LEVEL``）。

    返回：
        ``agent`` 日志器。重复调用只生效一次；文件创建失败时降级为仅控制台。
    """
    global _INITIALIZED
    logger = logging.getLogger("agent")
    if _INITIALIZED:
        return logger

    if level is None:
        level = config.get_settings().log_level
    root = logging.getLogger()
    root.setLevel(resolve_level(level))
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