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
import unicodedata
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
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"sk-\w{20,}"),
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"ghp_\w{30,}"),
    re.compile(r"tvly-\w{10,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"xox[abpr]-[A-Za-z0-9-]{10,}"),
    re.compile(r"xapp-[A-Za-z0-9-]{10,}"),
    re.compile(r"AIza[0-9A-Za-z_-]{35}"),
    re.compile(
        r"(?<![A-Za-z0-9_])(?:PASSWORD|PASSWD|SECRET|TOKEN|API_KEY|ACCESS_KEY)\s*[=:]\s*\S+",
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

# A4：通用键值脱敏。键名按 _、-、. 与驼峰拆段后判断语义，值支持引号包裹
# （可含空格）与不带引号的普通值。
_GENERIC_KV_RE = re.compile(
    r"""(?<![A-Za-z0-9_.])(?P<kq>["']?)(?P<key>[A-Za-z0-9_.-]+)(?P=kq)
    \s*(?P<sep>[:=])\s*
    (?:
        "(?P<dq>(?:\\.|[^"\\])*)"
      | '(?P<sq>(?:\\.|[^'\\])*)'
      | (?P<uval>[^\s,;&"']+)
    )""",
    re.VERBOSE,
)

# 键名最后一段命中即视为敏感。
_SECRET_KEY_LAST_SEGMENTS = frozenset(
    {
        "password",
        "passwd",
        "passphrase",
        "pass",
        "pwd",
        "secret",
        "token",
        "credential",
        "credentials",
    }
)

# 相邻两段拼接后命中即视为敏感（api_key / apiKey / x-api-key 等）。
_SECRET_KEY_JOINED_SEGMENTS = frozenset(
    {"apikey", "accesskey", "secretkey", "privatekey"}
)

# shell 的当前目录变量与 sudoers 的 NOPASSWD，不算凭据。
_KEY_NAME_EXCEPTIONS = frozenset({"pwd", "oldpwd", "nopasswd"})

# 命令行凭据：值支持引号（可含空格）或普通参数。
_ARG_VALUE_PATTERN = (
    r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|[^\s,;&|"\']+'
)

_CURL_USER_RE = re.compile(
    r"(?i)(?P<prefix>(?<![\w-])curl\b[^;&|\n]{0,512}?\s"
    r"(?:--user(?:\s+|=)|-(?!--)[A-Za-z]*u(?:\s+|=)?))"
    r"(?P<value>" + _ARG_VALUE_PATTERN + r")"
)

# A5：空格分隔的敏感选项（--password X 等）。选项名必须完整匹配，
# 下一个参数以 -- 开头时视为另一个选项，不吞掉。
_OPTION_VALUE_RE = re.compile(
    r"(?i)(?P<prefix>(?<![\w-])--(?:password|passwd|token|secret|api-key)\s+)"
    r"(?!--)(?P<value>" + _ARG_VALUE_PATTERN + r")"
)

# A5：中文键名后接 =、＝、:、：，或「是」「为」（可再接冒号）的值。
# \s 已含全角空格 U+3000；分隔符与值先 NFKC 再判断。值允许全角空格连接的
# 连续段（如「令牌：ａｂｃｄ　１２３４」整体打码，避免只打前半截）。
_CN_VALUE_PATTERN = (
    r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\''
    r"|[^\s,;&|\"']+(?:　+[^\s,;&|\"']+)*"
)
_CN_KV_RE = re.compile(
    r"(?P<prefix>(?:密码|密碼|口令|密钥|令牌)\s*(?:[=＝:：]|(?:是|为)\s*[=＝:：]?)\s*)"
    r"(?P<value>" + _CN_VALUE_PATTERN + r")"
)

# A5：中文键值两侧的引号与括号（含全角），判断误报时先剥掉。
_CN_VALUE_WRAPPERS = "\"'“”‘’「」『』（）()[]【】"

# A5：敏感 XML 标签内的文本；标签名允许命名空间前缀，内容允许 CDATA。
_XML_SECRET_RE = re.compile(
    r"(?is)(?P<prefix><(?P<tag>(?:[A-Za-z_][A-Za-z0-9_.-]*:)?"
    r"(?:password|passwd|secret|token|api[_-]?key"
    r"|access_token|refresh_token|client_secret))\b[^>]*>)"
    r"(?P<value><!\[CDATA\[.*?\]\]>|[^<]+?)"
    r"(?P<close></(?P=tag)\s*>)"
)

_SSHPASS_RE = re.compile(
    r"(?i)(?P<prefix>(?<![\w-])sshpass\b[^;&|\n]{0,256}?\s-p(?:\s+|=)?)"
    r"(?P<value>" + _ARG_VALUE_PATTERN + r")"
)

_DB_QUOTED_PASSWORD_RE = re.compile(
    r"(?i)(?P<prefix>(?<![\w-])(?:mysql|mysqldump|mariadb|psql)\b"
    r"[^;&|\n]{0,512}?\s-p\s*)"
    r"(?P<value>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*')"
)

_API_KEY_HEADER_RE = re.compile(
    r"(?i)(?P<prefix>\bX-Api-Key\s*[:=]\s*)"
    r"(?P<value>" + _ARG_VALUE_PATTERN + r")"
)

_AUTH_BASIC_RE = re.compile(
    r"(?i)(?P<prefix>\bAuthorization\s*:\s*Basic\s+)(?P<value>[^\s,;&]+)"
)

# A5：常见命令行密码参数。规则限定在命令名（及子命令）之后，避免误伤
# docker run -p、grep -a、ls -a、cp -P 等无关选项。
_DOCKER_LOGIN_PASSWORD_RE = re.compile(
    r"(?i)(?P<prefix>(?<![\w-])(?:docker|podman)\s+login\b"
    r"[^;&|\n]{0,512}?\s-p(?:\s+|=|(?=\S)))"
    r"(?P<value>" + _ARG_VALUE_PATTERN + r")"
)

_REDIS_CLI_PASSWORD_RE = re.compile(
    r"(?i)(?P<prefix>(?<![\w-])redis-cli\b[^;&|\n]{0,512}?"
    r"\s(?:-a|--pass)(?:\s+|=))"
    r"(?P<value>" + _ARG_VALUE_PATTERN + r")"
)

# zip/unzip 的 -P 区分大小写：小写 -p（unzip 解压到 stdout）不是密码。
_ZIP_PASSWORD_RE = re.compile(
    r"(?P<prefix>(?<![\w-])(?:zip|unzip)\b[^;&|\n]{0,512}?\s-P(?:\s+|=))"
    r"(?P<value>" + _ARG_VALUE_PATTERN + r")"
)

_7Z_PASSWORD_RE = re.compile(
    r"(?i)(?P<prefix>(?<![\w-])(?:7z|7za|7zr|7zz)\b[^;&|\n]{0,512}?\s-p)"
    r"(?P<value>" + _ARG_VALUE_PATTERN + r")"
)

# htpasswd：含 b 的任意短选项簇（-b/-cb/-bB/-Bb/-b -B 等）下最后一个位置参数是密码。
_HTPASSWD_COMMAND_RE = re.compile(r"(?<![\w-])htpasswd\b[^;&|\n]{0,256}")
_HTPASSWD_TOKEN_RE = re.compile(r'"[^"]*"|\'[^\']*\'|[^\s]+')

# openssl：所有子命令（含 enc）的 -k 仅在紧跟空白或 = 时认作密码，不误伤 -key/-kfile；
# -pass pass:<值> 单独匹配，短密码（如 pass:x）也打码。
_OPENSSL_K_PASSWORD_RE = re.compile(
    r"(?i)(?P<prefix>(?<![\w-])openssl\b[^;&|\n]{0,512}?"
    r"\s-k(?:\s+|=)\s*)"
    r"(?P<value>" + _ARG_VALUE_PATTERN + r")"
)
_OPENSSL_PASS_PASSWORD_RE = re.compile(
    r"(?i)(?P<prefix>(?<![\w-])openssl\b[^;&|\n]{0,512}?"
    r"\s-pass(?:\s+|=)\s*pass:)(?P<value>[^\s,;&|]+)"
)

_AWS_CONFIGURE_SECRET_RE = re.compile(
    r"(?i)(?P<prefix>(?<![\w-])aws\s+configure\s+set\s+"
    r"[A-Za-z0-9_.-]*(?:secret_access_key|session_token)\s+)"
    r"(?P<value>" + _ARG_VALUE_PATTERN + r")"
)


def _split_key_segments(key: str) -> list[str]:
    """按 ``_``、``-``、``.`` 与驼峰把键名拆成小写段。"""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key)
    spaced = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", spaced)
    return [part.lower() for part in re.split(r"[_.-]+", spaced) if part]


def _redact_generic_kv(match: re.Match[str]) -> str:
    key = match.group("key")
    if key.lower() in _KEY_NAME_EXCEPTIONS:
        return match.group(0)
    segments = _split_key_segments(key)
    if not segments:
        return match.group(0)
    last = segments[-1]
    hit = (
        last in _SECRET_KEY_LAST_SEGMENTS
        or last.endswith("password")
        or any(
            left + right in _SECRET_KEY_JOINED_SEGMENTS
            for left, right in zip(segments, segments[1:])
        )
    )
    if not hit:
        return match.group(0)

    if match.group("dq") is not None:
        value, quote = match.group("dq"), '"'
        content_start = match.start("dq") - match.start()
    elif match.group("sq") is not None:
        value, quote = match.group("sq"), "'"
        content_start = match.start("sq") - match.start()
    else:
        value, quote = match.group("uval"), ""
        content_start = match.start("uval") - match.start()

    if value is None or len(value) < 4:
        return match.group(0)
    if last == "token" and value.isdigit():
        return match.group(0)
    original = match.group(0)
    return original[:content_start] + "***" + quote


def _mask_xml_secret(match: re.Match[str]) -> str:
    value = match.group("value")
    masked = "<![CDATA[***]]>" if value.startswith("<![CDATA[") else "***"
    return match.group("prefix") + masked + match.group("close")


def _mask_cn_value(match: re.Match[str]) -> str:
    """中文键值打码；剥掉引号/括号后没有 ASCII 字母数字（或过短）时不打码。"""
    value = match.group("value")
    quote = ""
    if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
        quote = value[0]
        core = value[1:-1]
    else:
        core = value
    core = core.strip(_CN_VALUE_WRAPPERS)
    core = unicodedata.normalize("NFKC", core).strip(_CN_VALUE_WRAPPERS)
    if len(core) < 4:
        return match.group(0)
    if not any(ch.isascii() and ch.isalnum() for ch in core):
        return match.group(0)
    return match.group("prefix") + quote + "***" + quote


def _mask_arg_value(match: re.Match[str]) -> str:
    value = match.group("value")
    if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
        return match.group("prefix") + value[0] + "***" + value[-1]
    return match.group("prefix") + "***"


def _redact_htpasswd_command(match: re.Match[str]) -> str:
    """htpasswd 短选项簇含 ``b`` 时只打码最后一个位置参数（密码）。"""
    segment = match.group(0)
    tokens = list(_HTPASSWD_TOKEN_RE.finditer(segment))
    if len(tokens) <= 1:
        return segment
    has_b = False
    positionals: list[re.Match[str]] = []
    skip_next = False
    for tok in tokens[1:]:
        if skip_next:
            skip_next = False
            continue
        text = tok.group(0)
        if len(text) >= 2 and text.startswith("-") and not text.startswith("--"):
            if "b" in text[1:]:
                has_b = True
            # -C（bcrypt cost）消耗下一个参数；C 后紧跟数字则已内联。
            c_pos = text.find("C", 1)
            if c_pos != -1 and c_pos == len(text) - 1:
                skip_next = True
            continue
        positionals.append(tok)
    if not has_b or len(positionals) < 2:
        return segment
    target = positionals[-1]
    raw = target.group(0)
    if len(raw) >= 2 and raw[0] in "\"'" and raw[-1] == raw[0]:
        replacement = raw[0] + "***" + raw[-1]
    else:
        replacement = "***"
    return segment[: target.start()] + replacement + segment[target.end() :]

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
    text = _CURL_USER_RE.sub(_mask_arg_value, text)
    text = _SSHPASS_RE.sub(_mask_arg_value, text)
    text = _DB_QUOTED_PASSWORD_RE.sub(_mask_arg_value, text)
    text = _API_KEY_HEADER_RE.sub(_mask_arg_value, text)
    text = _AUTH_BASIC_RE.sub(_mask_arg_value, text)
    text = _OPTION_VALUE_RE.sub(_mask_arg_value, text)
    text = _DOCKER_LOGIN_PASSWORD_RE.sub(_mask_arg_value, text)
    text = _REDIS_CLI_PASSWORD_RE.sub(_mask_arg_value, text)
    text = _ZIP_PASSWORD_RE.sub(_mask_arg_value, text)
    text = _7Z_PASSWORD_RE.sub(_mask_arg_value, text)
    text = _HTPASSWD_COMMAND_RE.sub(_redact_htpasswd_command, text)
    text = _OPENSSL_K_PASSWORD_RE.sub(_mask_arg_value, text)
    text = _OPENSSL_PASS_PASSWORD_RE.sub(_mask_arg_value, text)
    text = _AWS_CONFIGURE_SECRET_RE.sub(_mask_arg_value, text)
    text = _CN_KV_RE.sub(_mask_cn_value, text)
    text = _XML_SECRET_RE.sub(_mask_xml_secret, text)
    text = _GENERIC_KV_RE.sub(_redact_generic_kv, text)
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
