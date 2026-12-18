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
import logging.handlers
import os
import re
import traceback
from pathlib import Path

from . import config
from . import secrets

LOG_FORMAT = "%(asctime)s | %(levelname)s | %(name)s | %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

# 日志文件轮转：单文件 5MB，保留 5 个备份（连同当前文件最多 6 个）。
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 5

# 全局脱敏正则：命中片段整体替换为 ***。
_REDACT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"Bearer\s+\S+", re.IGNORECASE),
    re.compile(r"x-pa-token[:=]\s*\S+", re.IGNORECASE),
    re.compile(r"sk-\w{20,}"),
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"ghp_\w{30,}"),
    re.compile(r"tvly-\w{10,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(
        r"(?:PASSWORD|PASSWD|SECRET|TOKEN|API_KEY|ACCESS_KEY)\s*[=:]\s*\S+",
        re.IGNORECASE,
    ),
)

# 数据库客户端命令里的 -p<密码>：只在命令名后匹配，避免误伤 find -print。
_DB_PASSWORD_RE = re.compile(
    r"(?P<prefix>(?<![\w-])(?:mysql|mysqldump|mariadb|psql)\b[^;&|\n]{0,512}?)"
    r"\s-p\S+",
    re.IGNORECASE,
)

# URL 中的 user:pass@：保留协议头，只打码凭据部分。
_URL_CREDENTIAL_RE = re.compile(
    r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]{0,31}://)"
    r"[^\s/@:]{1,256}:[^\s/@]{1,256}@"
)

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


def redact_text(value: str) -> str:
    """把文本里的密钥形态与运行期登记的密钥值替换为 ``***``。"""
    if not isinstance(value, str) or not value:
        return value
    text = value
    for pattern in _REDACT_PATTERNS:
        text = pattern.sub("***", text)
    text = _DB_PASSWORD_RE.sub(
        lambda match: f"{match.group('prefix')} -p***", text
    )
    text = _URL_CREDENTIAL_RE.sub(lambda match: f"{match.group('scheme')}***@", text)
    for secret in sorted(secrets.known_secret_values(), key=len, reverse=True):
        if secret and secret != "***":
            text = text.replace(secret, "***")
    return text


class RedactFilter(logging.Filter):
    """全局日志脱敏过滤器：挂在根日志器所有 handler 上。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - 格式化异常时不拦截日志
            message = str(record.msg)
        redacted = redact_text(message)
        if redacted != message or not isinstance(record.msg, str):
            record.msg = redacted
            record.args = ()
        if record.exc_info:
            try:
                exc_text = "".join(traceback.format_exception(*record.exc_info))
            except Exception:  # noqa: BLE001 - 异常文本不可格式化时保留原样
                exc_text = record.exc_text or ""
            record.exc_text = redact_text(exc_text)
        if record.stack_info:
            record.stack_info = redact_text(record.stack_info)
        return True


def install_redact_filter(target: logging.Logger | None = None) -> None:
    """把 :class:`RedactFilter` 挂到目标日志器所有 handler 上（不重复挂）。"""
    logger_obj = target if target is not None else logging.getLogger()
    for handler in logger_obj.handlers:
        if not any(isinstance(item, RedactFilter) for item in handler.filters):
            handler.addFilter(RedactFilter())


class SafeRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """轮转失败（如 Windows 多进程占用文件）时继续追加当前文件，不丢日志。"""

    def doRollover(self) -> None:  # noqa: N802 - 覆盖标准库方法名
        try:
            super().doRollover()
        except OSError:  # 含 PermissionError：文件被其他进程占用
            if self.stream is not None:
                try:
                    self.stream.close()
                except Exception:  # noqa: BLE001 - 清理失败不影响后续写
                    pass
                self.stream = None
            try:
                self.stream = self._open()
            except Exception:  # noqa: BLE001 - 打开失败交由 emit 继续尝试
                self.stream = None


def setup_logging(
    level: int | str | None = None,
    log_file: Path | str | None = None,
) -> logging.Logger:
    """初始化根日志器：控制台 + 轮转文件双输出，按级别分流。

    参数：
        level: 日志级别（int 或 DEBUG/INFO/WARNING/ERROR）；``None`` 时读取
            ``config.get_settings().log_level``（环境变量 ``LOG_LEVEL``）。
        log_file: 日志文件路径；``None`` 时用 ``settings.log_file``
            （``agent.log``），daemon 进程传 ``settings.daemon_log_file``。

    返回：
        ``agent`` 日志器。重复调用只生效一次；文件创建失败时降级为仅控制台。
    """
    global _INITIALIZED
    logger = logging.getLogger("agent")
    root = logging.getLogger()
    if _INITIALIZED:
        install_redact_filter(root)
        return logger

    if level is None:
        level = config.get_settings().log_level
    resolved = resolve_level(level)
    debug = debug_enabled()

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

    # 文件：INFO 及以下（DEBUG）完整落盘，保留异常堆栈；5MB × 5 备份轮转。
    file_formatter = logging.Formatter(LOG_FORMAT, datefmt=DATE_FORMAT)
    try:
        if log_file is None:
            path = config.get_settings().log_file
        else:
            path = Path(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = SafeRotatingFileHandler(
            path,
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        file_handler.setLevel(file_level)
        file_handler.setFormatter(file_formatter)
        root.addHandler(file_handler)
    except Exception:  # 例如目录无写权限：降级为控制台输出
        logger.warning("无法写入日志文件，已降级为仅控制台输出", exc_info=True)

    install_redact_filter(root)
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
