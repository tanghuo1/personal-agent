"""日志初始化（规格 3.1.7 / 3.4.2 / CLI v3 F1）。

日志按级别分流：
- INFO 及以下只写 ``data/agent.log``；控制台默认只保留 WARNING 以上。
- 工具摘要、回复文本、可读错误由 CLI 层直接打印，不经过日志系统。
- ``PERSONAL_AGENT_DEBUG=1`` 时控制台放开 DEBUG/INFO 调试细节，默认关闭。
- 控制台不打印异常堆栈（错误单行可读），完整堆栈仍写入日志文件。

级别约定：INFO=对话/模型/工具/记忆读写，WARNING=降级处理，ERROR=异常原因。
不得记录完整 API Key 或完整消息内容；如需展示密钥请使用 :func:`mask_secret`。
"""

from __future__ import annotations

import copy
import logging
import os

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

# 视为“关闭”的调试开关取值。
_DEBUG_FALSE_VALUES = {"0", "false", "no", "off", "none", "disable", "disabled"}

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


def debug_enabled() -> bool:
    """是否开启调试输出（控制台显示 DEBUG/INFO 日志与工具原始 JSON）。

    开关来源：环境变量 ``PERSONAL_AGENT_DEBUG``（规格 CLI v3 F1）；兼容
    ``AGENT_DEBUG`` / ``DEBUG``。未开启时为 False。
    """
    for name in ("PERSONAL_AGENT_DEBUG", "AGENT_DEBUG", "DEBUG"):
        value = os.environ.get(name, "").strip()
        if value and value.lower() not in _DEBUG_FALSE_VALUES:
            return True
    return False


class _ConsoleFormatter(logging.Formatter):
    """控制台专用格式化器：剥离异常堆栈，保证错误单行可读。

    通过在副本上清除 ``exc_info``/``exc_text``/``stack_info`` 后交给默认
    格式化，避免污染其它 handler 共享的同一条 ``LogRecord``。
    """

    def format(self, record: logging.LogRecord) -> str:
        record = copy.copy(record)
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        return super().format(record)


def setup_logging(level: int | str | None = None) -> logging.Logger:
    """初始化根日志器：控制台 + 文件双输出，按级别分流。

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
    resolved = resolve_level(level)
    debug = debug_enabled()

    root = logging.getLogger()
    # 根级别恒为配置值（默认 INFO）。调试模式只放开 agent 命名空间，
    # 避免 openai/httpx/httpcore 的 DEBUG 日志把消息正文或请求体写入日志。
    root.setLevel(resolved)

    console_level = logging.DEBUG if debug else logging.WARNING
    file_level = logging.DEBUG if debug else resolved

    if debug:
        # 仅放开 agent 命名空间的 DEBUG/INFO 调试细节；第三方 SDK 保持 INFO 以上。
        logging.getLogger("agent").setLevel(logging.DEBUG)

    # 控制台：默认只显示 WARNING 以上；调试模式放开 agent 的 DEBUG/INFO；剥离堆栈。
    console = logging.StreamHandler()
    console.setLevel(console_level)
    console.setFormatter(_ConsoleFormatter(LOG_FORMAT, datefmt=DATE_FORMAT))
    root.addHandler(console)

    # 文件：INFO 及以下（DEBUG）完整落盘，保留异常堆栈。
    file_formatter = logging.Formatter(LOG_FORMAT, datefmt=DATE_FORMAT)
    try:
        settings = config.get_settings()
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(settings.log_file, encoding="utf-8")
        file_handler.setLevel(file_level)
        file_handler.setFormatter(file_formatter)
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
