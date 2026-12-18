"""集中配置模块（规格 3.1.1 / 3.4.1）。

所有可调项均可通过环境变量覆盖，默认值统一在本模块维护；
其他模块只从本模块读取配置，不直接散落读取 ``os.environ``。
"""

from __future__ import annotations

import contextvars
import json
import logging
import math
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from .secrets import resolve_secret
from .config_constants import *  # noqa: F401,F403
from .config_constants import _BROWSER_TRUTHY  # noqa: F401
from .config_env import (  # noqa: F401
    _env_csv,
    _env_float,
    _env_int,
    _env_optional_positive_int,
    _env_str,
    _resolve_data_dir,
)
from .config_getters import *  # noqa: F401,F403
from .config_getters import (  # noqa: F401
    _load_env_mail_accounts,
    _load_file_mail_accounts,
    _mail_bool,
    _mail_port,
    _normalize_mail_account,
    _normalize_mail_items,
    _positive_env_int,
)
from .config_paths import is_frozen, app_data_dir, install_root  # noqa: F401
from .config_persisted import *  # noqa: F401,F403
from .config_persisted import (  # noqa: F401
    _load_persisted_config,
    _persisted_model_of,
    _resolve_persisted_model,
)
from .config_settings import Settings

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 运行期路径（打包态与开发态分离）
# ---------------------------------------------------------------------------
def default_data_dir() -> Path:
    """返回默认数据目录：打包态为应用数据目录，开发态为仓库内 ``data/``。

    参数：无。
    返回：数据目录路径。
    """
    if is_frozen():
        return app_data_dir()
    return PROJECT_ROOT / "data"


def env_file_path() -> Path:
    """返回 .env 路径：打包态在应用数据目录，开发态在项目根目录。

    参数：无。
    返回：.env 文件路径。
    """
    if is_frozen():
        return app_data_dir() / ".env"
    return PROJECT_ROOT / ".env"


def default_env_content() -> str:
    """返回首启生成的默认 .env 内容（取值来自本模块常量，不硬编码版本）。

    G3：``DEFAULT_MODEL`` 故意留空——Magpie Agents 页会把选中的模型写入
    ``data/config.json``，若这里写死就会盖住插件的写入结果。模型解析顺序为
    ``DEFAULT_MODEL``（.env / 环境变量）→ ``data/config.json`` 的
    ``default_model`` → ``AGENT_MODEL``；开箱可用由 ``AGENT_MODEL`` 兜底。

    返回：.env 文本内容。
    """
    return "\n".join(
        [
            "# personal-agent 自动生成的默认配置，可直接修改后重启生效。",
            "# Magpie 本机网关地址（HTTP 明文）。",
            f"MAGPIE_BASE_URL={DEFAULT_MAGPIE_BASE_URL}",
            "# 本机网关占位密钥（本机网关不校验）。",
            f"MAGPIE_API_KEY={DEFAULT_MAGPIE_API_KEY}",
            "# 调用方标识，Magpie 用量页按它归类统计。",
            f"MAGPIE_CALLER_ID={DEFAULT_MAGPIE_CALLER_ID}",
            "# 默认模型（网关模型 id）：由 Magpie Agents 页或手动填写；",
            "# 留空时回退 data/config.json（Magpie 写入）→ AGENT_MODEL。",
            "DEFAULT_MODEL=",
            "# 兜底模型（网关模型 id）：DEFAULT_MODEL 与 config.json 都没有时使用。",
            f"AGENT_MODEL={DEFAULT_GATEWAY_MODEL}",
            "# 备用模型链（逗号分隔的网关模型 id）：主模型超时/5xx/429/404/空响应时依次尝试。",
            "# 留空表示不启用 fallback；401/403 与 400 参数错误不会换模型。",
            "MODEL_FALLBACKS=",
            "# 发信撤回窗口（秒）：0 = 立即发送；桌面端推荐 30（窗口内可在通知/操作记录撤回）。",
            "MAIL_SEND_DELAY_SECONDS=0",
            "",
        ]
    )


def ensure_app_files() -> bool:
    """打包态首启准备：建数据目录并生成默认 .env（已存在则不覆盖）。

    开发态不做任何事（保持开发行为不变）。

    参数：无。
    返回：数据目录与 .env 已就绪时返回 True，否则返回 False。
    """
    if not is_frozen():
        return False
    data_dir = default_data_dir()
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("创建数据目录失败：%s", exc)
        return False
    env_path = env_file_path()
    if env_path.exists():
        return True
    try:
        env_path.write_text(default_env_content(), encoding="utf-8")
    except OSError as exc:
        logger.warning("生成默认 .env 失败：%s", exc)
        return False
    logger.info("已生成默认配置：%s", env_path)
    return True


# 项目根目录：开发态为源码仓库根；打包态为 exe 所在目录（onedir 安装目录）。
# 只读资源（skills/、prompts/）从这里读取，随 dist 一起分发；
PROJECT_ROOT = (
    Path(__file__).resolve().parent.parent if not is_frozen() else install_root()
)

# 沙箱根环境变量：打包态下文件/shell 工具可访问的范围。
# 为空时用进程当前工作目录（用户从哪个目录启动 exe 就在哪操作）。
WORKSPACE_ENV = "AGENT_WORKSPACE"

# 全盘模式的显式取值（环境变量或 config.json 的 ``workspace`` 字段）。
# 设为该值表示「不限制在单一工作区内」，允许访问整机文件；
# symlink/junction 防护与权限模式闸门仍然生效。
WORKSPACE_UNRESTRICTED_VALUES = frozenset({"*", "unrestricted", "any", "all"})
PERSISTED_WORKSPACE_KEY = "workspace"


def _workspace_unrestricted_from_env() -> bool:
    """环境变量或（仅打包态）config.json 是否要求全盘模式。

    环境变量在任何形态下都生效；``config.json`` 只在打包态读取，且只读
    当前数据目录下的那一份——不回落到 ``%APPDATA%``，否则开发态/测试会被
    用户机器上的真实配置污染。
    """
    raw = os.environ.get(WORKSPACE_ENV, "").strip().lower()
    if raw in WORKSPACE_UNRESTRICTED_VALUES:
        return True
    if raw:
        # 环境变量显式给出了具体目录：它就是最终工作区，config.json 不得覆盖。
        return False
    if not is_frozen():
        return False
    value = _load_persisted_config(
        persisted_config_file(get_settings().data_dir)
    ).get(PERSISTED_WORKSPACE_KEY)
    if isinstance(value, str) and value.strip().lower() in WORKSPACE_UNRESTRICTED_VALUES:
        return True
    return False


def workspace_unrestricted() -> bool:
    """文件/shell 工具是否处于「全盘模式」（不限制在单一工作区内）。"""
    return _workspace_unrestricted_from_env()


def _filesystem_root(anchor: Path) -> Path:
    """返回 anchor 所在盘的根目录；取不到时退回 anchor。"""
    try:
        return Path(anchor.anchor) if anchor.anchor else anchor
    except (OSError, RuntimeError, ValueError):
        return anchor


def workspace_base() -> Path:
    """返回「真实」工作目录（shell cwd、界面显示、git 探测用它）。

    与 :func:`workspace_root` 的区别：全盘模式下 root 会放大到盘符根（仅供
    containment 检查），但 shell 的工作目录与界面显示必须仍是真实目录。

    判定顺序：开发态 ``PROJECT_ROOT``；打包态
    ``AGENT_WORKSPACE``（非通配值）→ 当前目录 → ``install_root()``。

    参数：无。
    返回：绝对路径形式的工作目录；任何异常都退回一个可用目录，不抛错。
    """
    if not _workspace_unrestricted_from_env():
        # 受限模式：与 workspace_root 完全一致，保持既有调用方/测试语义。
        return workspace_root()
    if not is_frozen():
        return PROJECT_ROOT
    return _configured_or_cwd_root()


def workspace_root() -> Path:
    """返回文件/shell 工具的沙箱根（可读写范围）。

    判定顺序：
    - 开发态：固定为 ``PROJECT_ROOT``（源码仓库根），不随 cwd 漂移；
    - 打包态：环境变量 ``AGENT_WORKSPACE`` > 当前工作目录 > ``install_root()``。
      即默认「用户从哪个目录启动 exe 就在哪操作」，安装目录只读也不影响使用。
    - 全盘模式（``AGENT_WORKSPACE=*`` 或 ``config.json`` 的 ``workspace: "*"``）：
      返回工作区所在的盘符根，使 containment 检查覆盖整机。

    参数：无。
    返回：绝对路径形式的沙箱根；任何异常都退回一个可用目录，不抛错。
    """
    if _workspace_unrestricted_from_env():
        base = _configured_or_cwd_root()
        return _filesystem_root(base)
    if not is_frozen():
        return PROJECT_ROOT
    configured = _configured_or_cwd_root()
    return configured


def _configured_or_cwd_root() -> Path:
    """解析环境变量/当前目录给出的基础目录（不含全盘模式处理）。

    通配值（``*`` 等）表示全盘模式，不是一个目录，必须跳过。
    """
    configured = os.environ.get(WORKSPACE_ENV, "").strip()
    if configured and configured.lower() not in WORKSPACE_UNRESTRICTED_VALUES:
        try:
            return Path(configured).expanduser().resolve()
        except (OSError, RuntimeError):
            try:
                return Path(configured).expanduser().absolute()
            except (OSError, RuntimeError):  # pragma: no cover - 极度异常路径
                logger.warning("环境变量 %s 无法解析，改用当前目录", WORKSPACE_ENV)
    try:
        return Path.cwd().resolve()
    except (OSError, RuntimeError):
        # cwd 被删除/无权限时退回安装目录，保证工具仍有一个绝对根。
        return install_root()

# 缺少可用网关配置时入口打印的配置说明，集中在此避免多处硬编码。
# P3-11：改为 Magpie 网关口径——本机 Magpie 网关免 Key，OPENAI_API_KEY 不再是必填项。
CONFIG_HELP = """\
未检测到可用的模型网关配置，程序无法调用模型。
本 CLI 默认接入本机 Magpie 网关（免 Key），请按以下步骤检查后重试：
  1. 先启动 Magpie 网关（默认地址 http://127.0.0.1:3425/v1）；
  2. 网关地址不同时，在项目根目录 .env 中设置 MAGPIE_BASE_URL；
  3. 可选：MAGPIE_API_KEY（占位 Key，本机网关不校验）、
     MAGPIE_CALLER_ID（调用方标识，默认 personal-agent，用于用量归类）；
  4. 可选：DEFAULT_MODEL（网关模型 id，省略时首轮对话自动解析）、
     AGENT_TEMPERATURE、AGENT_MAX_TOKENS、DATA_DIR、HISTORY_LIMIT、
     TOOL_CALL_LIMIT、REQUEST_TIMEOUT、LOG_LEVEL。
OPENAI_API_KEY 仅在直连 OpenAI 兼容服务时需要，不是必填项。
程序已安全退出，不会发起任何模型请求。
"""


def _load_dotenv_safe() -> None:
    """尽量加载配置文件目录下的 .env。

    开发态加载项目根目录的 .env；打包态加载应用数据目录的 .env
    （首启时自动生成，见 :func:`ensure_app_files`）。

    未安装 python-dotenv（例如仅做语法/干跑检查）时静默跳过，
    保证无第三方依赖时配置模块仍可导入。
    """
    try:
        from dotenv import load_dotenv  # pyright: ignore[reportMissingImports]
    except ImportError:  # 依赖尚未安装时不影响导入
        logger.warning("未安装 python-dotenv，已跳过 .env 加载")
        return
    try:
        load_dotenv(env_file_path())
    except Exception as exc:  # .env 损坏或读取失败不应影响启动
        logger.warning("加载 .env 失败，已忽略：%s", exc)


def _bootstrap_env() -> None:
    """启动准备：打包态先生成默认 .env，再加载配置。"""
    ensure_app_files()
    _load_dotenv_safe()


_bootstrap_env()


# ---------------------------------------------------------------------------
# 阶段 I-B：权限模式与受控 shell 的运行期读取函数
# ---------------------------------------------------------------------------
_PERMISSION_OVERRIDE: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "pa_permission_override", default=None
)


def set_permission_override(mode: str | None) -> contextvars.Token:
    """为当前线程/上下文设置显式权限模式，返回可用于恢复的 token。

    daemon 的每个 turn 用 ``TurnContext.permission_mode`` 调用它，使工具
    handler 内部的 ``get_permission_mode()`` 也看到本轮模式，而不是进程默认值。
    """
    if mode is not None and mode not in PERMISSION_MODES:
        raise ValueError(f"非法权限模式：{mode!r}")
    return _PERMISSION_OVERRIDE.set(mode)


def reset_permission_override(token: contextvars.Token) -> None:
    """恢复 :func:`set_permission_override` 之前的权限模式。"""
    _PERMISSION_OVERRIDE.reset(token)


def get_permission_mode() -> str:
    """返回当前权限模式：``readonly`` / ``ask`` / ``auto``。

    显式覆盖（daemon 的 per-turn context）优先；否则取环境变量
    ``PERMISSION_MODE``（或 .env），默认 ``ask``；非法取值回退默认模式。
    """
    override = _PERMISSION_OVERRIDE.get()
    if override in PERMISSION_MODES:
        return str(override)
    mode = _env_str("PERMISSION_MODE", DEFAULT_PERMISSION_MODE).lower()
    if mode in PERMISSION_MODES:
        return mode
    logger.warning("PERMISSION_MODE 取值非法（%s），回退默认 %s", mode, DEFAULT_PERMISSION_MODE)
    return DEFAULT_PERMISSION_MODE


def get_settings() -> Settings:
    """读取当前环境变量并返回配置快照。

    每次调用都重新读取环境变量，便于测试时通过 ``DATA_DIR`` 等变量切换目录。

    持久化默认模型的优先级（规格 CLI v3 5.3）：``DEFAULT_MODEL``（.env 或环境变量）
    → ``data/config.json`` 的 ``default_model``（Magpie 插件写入）→ 空字符串，
    由调用方回退到 ``AGENT_MODEL``。
    """
    ensure_app_files()
    data_dir = _resolve_data_dir(_env_str("DATA_DIR", str(default_data_dir())))
    default_model, model_source = _resolve_persisted_model(data_dir)
    history_keep_recent = _env_int(
        "HISTORY_KEEP_RECENT", DEFAULT_HISTORY_KEEP_RECENT
    )
    if history_keep_recent < 0:
        history_keep_recent = DEFAULT_HISTORY_KEEP_RECENT
    transcribe_max_bytes = _env_int(
        "TRANSCRIBE_MAX_BYTES", DEFAULT_TRANSCRIBE_MAX_BYTES
    )
    if transcribe_max_bytes <= 0:
        transcribe_max_bytes = DEFAULT_TRANSCRIBE_MAX_BYTES
    transcribe_timeout = _env_float(
        "TRANSCRIBE_TIMEOUT", DEFAULT_TRANSCRIBE_TIMEOUT
    )
    if transcribe_timeout <= 0:
        transcribe_timeout = DEFAULT_TRANSCRIBE_TIMEOUT
    return Settings(
        api_key=resolve_secret(_env_str("OPENAI_API_KEY", "")),
        base_url=_env_str("OPENAI_BASE_URL", DEFAULT_BASE_URL),
        model=_env_str("AGENT_MODEL", DEFAULT_MODEL),
        temperature=_env_float("AGENT_TEMPERATURE", DEFAULT_TEMPERATURE),
        max_tokens=_env_int("AGENT_MAX_TOKENS", DEFAULT_MAX_TOKENS),
        history_limit=_env_int("HISTORY_LIMIT", DEFAULT_HISTORY_LIMIT),
        history_token_budget=_env_int(
            "HISTORY_TOKEN_BUDGET", DEFAULT_HISTORY_TOKEN_BUDGET
        ),
        history_keep_recent=history_keep_recent,
        tool_call_limit=_env_int("TOOL_CALL_LIMIT", DEFAULT_TOOL_CALL_LIMIT),
        request_timeout=_env_float("REQUEST_TIMEOUT", DEFAULT_REQUEST_TIMEOUT),
        log_level=_env_str("LOG_LEVEL", DEFAULT_LOG_LEVEL),
        data_dir=data_dir,
        magpie_base_url=_env_str("MAGPIE_BASE_URL", DEFAULT_MAGPIE_BASE_URL),
        magpie_api_key=resolve_secret(
            _env_str("MAGPIE_API_KEY", DEFAULT_MAGPIE_API_KEY)
        ),
        default_model=default_model,
        magpie_caller_id=_env_str("MAGPIE_CALLER_ID", DEFAULT_MAGPIE_CALLER_ID),
        default_model_source=model_source,
        permission_mode=get_permission_mode(),
        shell_timeout=get_shell_timeout(),
        shell_max_output_chars=get_shell_max_output_chars(),
        mcp_enabled=mcp_enabled(data_dir),
        context_window=get_context_window(),
        thinking_level=get_thinking_level(),
        show_thinking=get_show_thinking(),
        bg_max_tasks=get_bg_max_tasks(),
        bg_timeout=get_bg_timeout(),
        notify_desktop=get_notify_desktop(),
        session_history_file=get_session_history_file(),
        task_tool_budget=_env_int("TASK_TOOL_BUDGET", DEFAULT_TASK_TOOL_BUDGET),
        task_timeout=_env_float("TASK_TIMEOUT", DEFAULT_TASK_TIMEOUT),
        model_fallbacks=_env_csv("MODEL_FALLBACKS"),
        fallback_models=_env_csv("FALLBACK_MODELS"),
        transcribe_base_url=_env_str("TRANSCRIBE_BASE_URL", ""),
        transcribe_api_key=resolve_secret(_env_str("TRANSCRIBE_API_KEY", "")),
        transcribe_model=_env_str(
            "TRANSCRIBE_MODEL", DEFAULT_TRANSCRIBE_MODEL
        )
        or DEFAULT_TRANSCRIBE_MODEL,
        transcribe_timeout=transcribe_timeout,
        transcribe_max_bytes=transcribe_max_bytes,
        memory_autoextract_enabled=get_memory_autoextract_enabled(),
        memory_autoextract_min_turns=get_memory_autoextract_min_turns(),
        memory_autoextract_max_facts=get_memory_autoextract_max_facts(),
        automation_enabled=get_automation_enabled(),
        automation_tick_seconds=get_automation_tick_seconds(),
        briefing_cron=get_briefing_cron(),
        watch_check_cron=get_watch_check_cron(),
        gateway_check_cron=get_gateway_check_cron(),
        calendar_ics_urls=get_calendar_ics_urls(),
        calendar_sync_cron=get_calendar_sync_cron(),
        followup_days=get_followup_days(),
        followup_cron=get_followup_cron(),
        outbound_proxy=get_outbound_proxy(),
        mail_send_delay_seconds=get_mail_send_delay_seconds(),
        file_history_max_turns=get_file_history_max_turns(),
        file_history_max_bytes=get_file_history_max_bytes(),
        file_history_max_file_bytes=get_file_history_max_file_bytes(),
        usage_daily_limit=get_usage_daily_limit(),
        usage_monthly_limit=get_usage_monthly_limit(),
    )


def is_configured() -> bool:
    """入口判断的模块级便捷封装（P2-4），供 CLI 直接调用。

    参数：无。
    返回：当前配置快照的 :attr:`Settings.is_configured`。
    """
    return get_settings().is_configured
