"""运行期配置读取函数（由 :mod:`agent.config` 集中 re-export）。"""

from __future__ import annotations

import json
import logging
import math
import os
from pathlib import Path

from .config_constants import *  # noqa: F401,F403
from .config_constants import _BROWSER_TRUTHY
from .config_paths import app_data_dir, install_root, is_frozen  # noqa: F401
from .config_env import (
    _env_csv,
    _env_float,
    _env_int,
    _env_optional_positive_int,
    _env_str,
    _resolve_data_dir,
)
from .config_mail import quarantine_corrupt_mail_accounts  # noqa: F401
from .config_mail import mail_config_file_corrupt, report_corrupt_mail_accounts
from .config_prefs import clamp_mail_send_delay_preference

logger = logging.getLogger("agent.config")


def _current_settings():
    """读取当前配置快照；通过 config 模块属性访问以兼容测试 monkeypatch。"""
    from . import config as _cfg

    return _cfg.get_settings()


def browser_persistent_profile_enabled() -> bool:
    """是否启用浏览器持久 profile（默认关；只认显式真值）。"""
    raw = os.getenv(BROWSER_PERSISTENT_PROFILE_ENV, "")
    return raw.strip().lower() in _BROWSER_TRUTHY


def browser_profile_dir(data_dir: Path | None = None) -> Path:
    """返回浏览器持久 profile 目录：``<DATA_DIR>/browser-profile/``。"""
    base = data_dir if data_dir is not None else _current_settings().data_dir
    return Path(base) / BROWSER_PROFILE_DIRNAME



def get_shell_timeout() -> float:
    """返回受控 shell 的默认超时秒数。

    取值来自环境变量 ``SHELL_TIMEOUT``，默认 30 秒；
    非数字或超出允许区间时回退默认值。

    参数：无。
    返回：超时秒数（float）。
    """
    value = _env_float("SHELL_TIMEOUT", DEFAULT_SHELL_TIMEOUT)
    if value < MIN_SHELL_TIMEOUT:
        return DEFAULT_SHELL_TIMEOUT
    if value > MAX_SHELL_TIMEOUT:
        return MAX_SHELL_TIMEOUT
    return value


def get_shell_max_output_chars() -> int:
    """返回受控 shell 单次输出的字符上限。

    取值来自环境变量 ``SHELL_MAX_OUTPUT_CHARS``，默认 8000；
    非数字或非正数时回退默认值。

    参数：无。
    返回：字符上限（int）。
    """
    value = _env_int("SHELL_MAX_OUTPUT_CHARS", DEFAULT_SHELL_MAX_OUTPUT_CHARS)
    if value <= 0:
        return DEFAULT_SHELL_MAX_OUTPUT_CHARS
    return value


def get_bg_max_tasks() -> int:
    """返回后台任务并发上限（默认 3）。

    取值来自环境变量 ``BG_MAX_TASKS``；非数字或超出 1–10 时收敛到区间内。

    参数：无。
    返回：并发上限（int，1–10）。
    """
    value = _env_int("BG_MAX_TASKS", DEFAULT_BG_MAX_TASKS)
    if value < MIN_BG_MAX_TASKS:
        return MIN_BG_MAX_TASKS
    if value > MAX_BG_MAX_TASKS:
        return MAX_BG_MAX_TASKS
    return value


def get_bg_timeout() -> float:
    """返回后台任务的单任务超时秒数（默认 600）。

    取值来自环境变量 ``BG_TIMEOUT``；非数字或超出 1–600 时收敛到区间内。

    参数：无。
    返回：超时秒数（float）。
    """
    value = _env_float("BG_TIMEOUT", DEFAULT_BG_TIMEOUT)
    if value < MIN_BG_TIMEOUT:
        return MIN_BG_TIMEOUT
    if value > MAX_BG_TIMEOUT:
        return MAX_BG_TIMEOUT
    return value


def get_notify_desktop() -> bool:
    """返回是否启用桌面通知（``NOTIFY_DESKTOP``，默认开）。

    关闭写法与 MCP 开关同口径：``0/false/off/no/disable/disabled``。
    未设置或取值无法识别时按默认（开）处理。

    参数：无。
    返回：启用返回 True，显式关闭返回 False。
    """
    raw = _env_str("NOTIFY_DESKTOP", "1" if DEFAULT_NOTIFY_DESKTOP else "0").strip().lower()
    if not raw:
        return DEFAULT_NOTIFY_DESKTOP
    if raw in NOTIFY_DISABLED_VALUES:
        return False
    return True


def get_push_channels() -> tuple[str, ...]:
    """返回启用的外部推送渠道列表（``PUSH_CHANNELS``，逗号分隔，默认空）。

    参数：无。
    返回：小写渠道名元组，去空白、去重并保持原顺序；未配置时为空元组。
    """
    raw = _env_str(PUSH_CHANNELS_ENV, "")
    channels: list[str] = []
    for part in raw.split(","):
        name = part.strip().lower()
        if name and name not in channels:
            channels.append(name)
    return tuple(channels)


def get_quiet_hours() -> str:
    """返回免打扰时段配置（``QUIET_HOURS``，形如 ``23:00-08:00``，默认空）。

    参数：无。
    返回：原始配置字符串；未配置时为空字符串（表示不启用）。
    """
    return _env_str(QUIET_HOURS_ENV, "")


def get_bark_key() -> str:
    """返回 Bark 推送 key（``BARK_KEY``，默认空）。"""
    return _env_str(BARK_KEY_ENV, "")


def get_ntfy_topic() -> str:
    """返回 ntfy 推送 topic（``NTFY_TOPIC``，默认空）。"""
    return _env_str(NTFY_TOPIC_ENV, "")


def get_feishu_webhook_url() -> str:
    """返回飞书机器人 Webhook 地址（``FEISHU_WEBHOOK_URL``，默认空）。"""
    return _env_str(FEISHU_WEBHOOK_URL_ENV, "")


def get_push_timeout() -> float:
    """返回外部推送单次 HTTP 请求超时秒数（``PUSH_TIMEOUT``，默认 5）。"""
    value = _env_float("PUSH_TIMEOUT", DEFAULT_PUSH_TIMEOUT)
    if value <= 0 or value > 60:
        return DEFAULT_PUSH_TIMEOUT
    return value


def get_memory_autoextract_enabled() -> bool:
    """返回是否启用每轮结束后的自动事实提炼（``MEMORY_AUTOEXTRACT_ENABLED``，默认开）。

    关闭写法与 ``NOTIFY_DESKTOP`` 同口径：``0/false/off/no/disable/disabled``。

    参数：无。
    返回：启用返回 True，显式关闭返回 False。
    """
    default = "1" if DEFAULT_MEMORY_AUTOEXTRACT_ENABLED else "0"
    raw = _env_str("MEMORY_AUTOEXTRACT_ENABLED", default).strip().lower()
    if not raw:
        return DEFAULT_MEMORY_AUTOEXTRACT_ENABLED
    if raw in NOTIFY_DISABLED_VALUES:
        return False
    return True


def get_memory_autoextract_min_turns() -> int:
    """返回触发事实提炼所需的本轮新增消息数（``MEMORY_AUTOEXTRACT_MIN_TURNS``）。

    默认 4；非正整数回退默认值。

    参数：无。
    返回：消息数阈值（>= 1）。
    """
    value = _env_int(
        "MEMORY_AUTOEXTRACT_MIN_TURNS", DEFAULT_MEMORY_AUTOEXTRACT_MIN_TURNS
    )
    if value <= 0:
        return DEFAULT_MEMORY_AUTOEXTRACT_MIN_TURNS
    return value


def get_memory_autoextract_max_facts() -> int:
    """返回单次提炼最多写入的事实条数（``MEMORY_AUTOEXTRACT_MAX_FACTS``）。

    默认 5；非正整数回退默认值。

    参数：无。
    返回：条数上限（>= 1）。
    """
    value = _env_int(
        "MEMORY_AUTOEXTRACT_MAX_FACTS", DEFAULT_MEMORY_AUTOEXTRACT_MAX_FACTS
    )
    if value <= 0:
        return DEFAULT_MEMORY_AUTOEXTRACT_MAX_FACTS
    return value


def _mail_bool(value: object, default: bool = True) -> bool:
    """把 JSON 里的 ssl 取值归一化为 bool（字符串 "false" 不能按真值处理）。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        raw = value.strip().lower()
        if raw in NOTIFY_DISABLED_VALUES:
            return False
        if raw in {"1", "true", "yes", "on", "enable", "enabled"}:
            return True
    return default


def _mail_port(value: object, default: int) -> int:
    """解析端口：非法 / 越界时回退默认端口。"""
    port: int | None = None
    if isinstance(value, bool):
        port = None
    elif isinstance(value, int):
        port = value
    elif isinstance(value, str) and value.strip().isdigit():
        port = int(value.strip())
    if port is None or not (1 <= port <= 65535):
        return default
    return port


def _normalize_mail_account(item: object, index: int) -> dict[str, object] | None:
    """校验并补全单个邮箱账号配置；缺关键字段时返回 None（跳过该条目）。

    只记录「第几项、缺什么」，不输出任何配置内容，避免密码进入日志。
    """
    if not isinstance(item, dict):
        logger.warning("MAIL_ACCOUNTS 第 %d 项不是 JSON 对象，已跳过", index + 1)
        return None

    def _text(key: str) -> str:
        value = item.get(key)
        return value.strip() if isinstance(value, str) else ""

    user = _text("user")
    imap_host = _text("imap_host")
    smtp_host = _text("smtp_host")
    if not user or not imap_host or not smtp_host:
        logger.warning(
            "MAIL_ACCOUNTS 第 %d 项缺少 user / imap_host / smtp_host，已跳过",
            index + 1,
        )
        return None

    password = ""
    for key in MAIL_PASSWORD_KEYS:
        candidate = item.get(key)
        if isinstance(candidate, str):
            password = candidate
            break

    return {
        "name": _text("name") or user,
        "imap_host": imap_host,
        "imap_port": _mail_port(item.get("imap_port"), MAIL_IMAP_DEFAULT_PORT),
        "smtp_host": smtp_host,
        "smtp_port": _mail_port(item.get("smtp_port"), MAIL_SMTP_DEFAULT_PORT),
        "user": user,
        MAIL_PASSWORD_KEY: password,
        "ssl": _mail_bool(item.get("ssl"), True),
    }


def _normalize_mail_items(payload: object, source: str) -> list[dict[str, object]]:
    """把 JSON 负载（数组或单个对象）归一化成账号列表。"""
    if isinstance(payload, dict):
        items: list[object] = [payload]
    elif isinstance(payload, list):
        items = payload
    else:
        logger.warning("%s 应为 JSON 数组，邮箱工具暂不可用", source)
        return []

    accounts: list[dict[str, object]] = []
    for index, item in enumerate(items):
        account = _normalize_mail_account(item, index)
        if account is not None:
            accounts.append(account)
    return accounts


def mail_accounts_file(data_dir: Path | None = None) -> Path:
    """返回邮箱账号配置文件路径：``<data_dir>/mail_accounts.json``。

    参数：data_dir 为数据目录，省略时用当前配置的数据目录。
    返回：配置文件 Path（文件可能不存在）。
    """
    base = data_dir if data_dir is not None else _current_settings().data_dir
    return Path(base) / MAIL_ACCOUNTS_FILENAME


def _load_env_mail_accounts() -> list[dict[str, object]]:
    """读取环境变量 ``MAIL_ACCOUNTS``（JSON 数组或单个对象）。"""
    raw = (os.getenv(MAIL_ACCOUNTS_ENV) or "").strip()
    if not raw:
        return []
    try:
        payload = json.loads(raw)
    except ValueError:
        logger.warning(
            "MAIL_ACCOUNTS 不是合法 JSON，邮箱工具暂不可用（不输出配置内容）"
        )
        return []
    return _normalize_mail_items(payload, "MAIL_ACCOUNTS")


def _load_file_mail_accounts() -> list[dict[str, object]]:
    """读取 ``DATA_DIR/mail_accounts.json``（配置向导保存的账号）。

    读取使用 ``utf-8-sig``，带 BOM 的合法 JSON 照常解析。解析失败或编码
    错误（如 GBK）时只返回空列表、不改名（改名只在保存接口里做，保证保存
    返回 409），并交给 :func:`report_corrupt_mail_accounts` 打 WARNING /
    在 daemon 里通知一次。
    """
    path = mail_accounts_file()
    try:
        if not path.is_file():
            return []
        raw = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        # 非 UTF-8（如 GBK）按损坏配置处理：不改名，通知/告警走同一流程。
        report_corrupt_mail_accounts(path)
        return []
    except OSError:
        logger.warning("读取 %s 失败，已忽略文件配置", MAIL_ACCOUNTS_FILENAME)
        return []
    if not raw.strip():
        return []
    try:
        payload = json.loads(raw)
    except ValueError:
        payload = None
    if not isinstance(payload, (list, dict)):
        report_corrupt_mail_accounts(path)
        return []
    return _normalize_mail_items(payload, MAIL_ACCOUNTS_FILENAME)


def get_mail_accounts() -> list[dict[str, object]]:
    """读取邮箱账号：合并环境变量 ``MAIL_ACCOUNTS`` 与 ``DATA_DIR/mail_accounts.json``。

    配置形状见模块常量区的说明：JSON 数组（也容忍单个对象）。未设置、
    JSON 非法或条目缺 ``user`` / ``imap_host`` / ``smtp_host`` 时跳过该来源/条目；
    合并后为空时工具层按 :func:`mail_config_file_corrupt` 区分「配置文件
    无法解析」与「邮箱未配置」，不抛异常。

    合并顺序：先读环境变量，再读文件；同名账号以文件（配置向导保存）为准，
    环境变量里的其余账号仍然生效。

    返回的字典包含 ``PASSWORD`` 字段，仅供 :mod:`tools.mail_tools` 建立连接；
    日志与工具返回值都不得输出它。

    参数：无。
    返回：账号字典列表（每次调用重新读取，便于测试切换）。
    """
    accounts = _load_env_mail_accounts()
    positions = {
        str(account.get("name")): index for index, account in enumerate(accounts)
    }
    for account in _load_file_mail_accounts():
        name = str(account.get("name"))
        if name in positions:
            accounts[positions[name]] = account
        else:
            positions[name] = len(accounts)
            accounts.append(account)
    return accounts


def get_mail_timeout() -> float:
    """返回邮箱 IMAP / SMTP 连接超时秒数（``MAIL_TIMEOUT``，默认 30）。

    取值非数字或超出 1–300 时回退默认值。

    参数：无。
    返回：超时秒数（float）。
    """
    value = _env_float("MAIL_TIMEOUT", DEFAULT_MAIL_TIMEOUT)
    if value < MIN_MAIL_TIMEOUT:
        return DEFAULT_MAIL_TIMEOUT
    if value > MAX_MAIL_TIMEOUT:
        return MAX_MAIL_TIMEOUT
    return value


def _preference_mail_send_delay_seconds() -> float | None:
    """读取偏好里的 ``mailSendDelaySeconds``；未设置或非法返回 None。

    直接读 ``preferences.json``，不经过 ``get_settings()``，避免配置构造时递归。
    """
    try:
        raw_dir = os.getenv("DATA_DIR", "").strip()
        if raw_dir:
            base = _resolve_data_dir(raw_dir)
        else:
            from . import config as _cfg

            base = _resolve_data_dir(str(_cfg.default_data_dir()))
        path = base / "preferences.json"
        if not path.exists():
            return None
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("mailSendDelaySeconds")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0:
        return None
    if number > MAX_MAIL_SEND_DELAY_SECONDS:
        return clamp_mail_send_delay_preference(number)
    return number


def get_mail_send_delay_seconds() -> float:
    """返回发信撤回窗口秒数（默认 0）。

    优先级：偏好 ``mailSendDelaySeconds`` > 环境变量 ``MAIL_SEND_DELAY_SECONDS`` > 0。
    0 表示审批通过后立即发送（保持原行为）；大于 0 时延迟发送并可撤回。
    环境变量非法、非有限数或负数一律回退 0。
    """
    preferred = _preference_mail_send_delay_seconds()
    if preferred is not None:
        return preferred
    try:
        raw = os.getenv(MAIL_SEND_DELAY_SECONDS_ENV)
        if raw is None or not raw.strip():
            return DEFAULT_MAIL_SEND_DELAY_SECONDS
        value = float(raw.strip())
    except (TypeError, ValueError):
        return DEFAULT_MAIL_SEND_DELAY_SECONDS
    if not math.isfinite(value) or value <= 0:
        return DEFAULT_MAIL_SEND_DELAY_SECONDS
    return value


def _positive_env_int(name: str, default: int) -> int:
    """读取正整数环境变量；缺失、非法或 <=0 时回退 ``default``。"""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def get_file_history_max_turns() -> int:
    """返回文件历史保留轮数上限（``FILE_HISTORY_MAX_TURNS``，默认 50）。"""
    return _positive_env_int(FILE_HISTORY_MAX_TURNS_ENV, FILE_HISTORY_MAX_TURNS)


def get_file_history_max_bytes() -> int:
    """返回文件历史总字节上限（``FILE_HISTORY_MAX_BYTES``，默认 1 GB）。"""
    return _positive_env_int(FILE_HISTORY_MAX_BYTES_ENV, FILE_HISTORY_MAX_BYTES)


def get_file_history_max_file_bytes() -> int:
    """返回单文件备份上限（``FILE_HISTORY_MAX_FILE_BYTES``，默认 20 MB）。"""
    return _positive_env_int(
        FILE_HISTORY_MAX_FILE_BYTES_ENV, FILE_HISTORY_MAX_FILE_BYTES
    )


def get_outbound_proxy() -> str:
    """返回联网工具显式出站代理（``OUTBOUND_PROXY``）；留空表示直连。

    只读 ``OUTBOUND_PROXY``，不读取 ``HTTP_PROXY`` 等系统代理环境变量。
    每次调用重新读环境变量，便于测试切换。

    参数：无。
    返回：去掉首尾空白的代理 URL；未设置或为空时返回空字符串。
    """
    return _env_str(OUTBOUND_PROXY_ENV, DEFAULT_OUTBOUND_PROXY)


def get_automation_enabled() -> bool:
    """返回是否启用本地自动化循环（``AUTOMATION_ENABLED``，默认开）。

    关闭写法与 ``NOTIFY_DESKTOP`` 同口径：``0/false/off/no/disable/disabled``。
    未设置或无法识别时按默认（开）处理。
    """
    default = "1" if DEFAULT_AUTOMATION_ENABLED else "0"
    raw = _env_str(AUTOMATION_ENABLED_ENV, default).strip().lower()
    if not raw:
        return DEFAULT_AUTOMATION_ENABLED
    if raw in NOTIFY_DISABLED_VALUES:
        return False
    return True


def get_automation_tick_seconds() -> float:
    """返回自动化循环 tick 间隔（``AUTOMATION_TICK_SECONDS``，默认 60 秒）。

    非数字或非正数时回退默认值。
    """
    value = _env_float(
        "AUTOMATION_TICK_SECONDS", float(DEFAULT_AUTOMATION_TICK_SECONDS)
    )
    if value <= 0:
        return float(DEFAULT_AUTOMATION_TICK_SECONDS)
    return value


def get_briefing_cron() -> str:
    """早报定时表达式（``BRIEFING_CRON``，默认 ``0 8 * * *``）。"""
    return _env_str("BRIEFING_CRON", DEFAULT_BRIEFING_CRON)


def get_watch_check_cron() -> str:
    """监控巡检定时表达式（``WATCH_CHECK_CRON``，默认 ``0 * * * *``）。"""
    return _env_str("WATCH_CHECK_CRON", DEFAULT_WATCH_CHECK_CRON)


FALLBACK_MODELS_ENV = "FALLBACK_MODELS"


def get_fallback_models() -> tuple[str, ...]:
    """返回自愈切备用模型列表（``FALLBACK_MODELS``，逗号分隔，默认空）。

    参数：无。
    返回：去空白、去重并按原顺序排列的模型 id 元组；未配置时为空元组（不切）。
    """
    raw = _env_str(FALLBACK_MODELS_ENV, "")
    models: list[str] = []
    for part in raw.split(","):
        name = part.strip()
        if name and name not in models:
            models.append(name)
    return tuple(models)


def get_gateway_check_cron() -> str:
    """网关巡检定时表达式（``GATEWAY_CHECK_CRON``，默认 ``30 * * * *``）。"""
    return _env_str("GATEWAY_CHECK_CRON", DEFAULT_GATEWAY_CHECK_CRON)


def get_calendar_ics_urls() -> tuple[str, ...]:
    """外部日历 ICS 订阅地址（``CALENDAR_ICS_URLS``，逗号分隔，默认空）。"""
    return _env_csv(CALENDAR_ICS_URLS_ENV)


def get_calendar_sync_cron() -> str:
    """外部日历同步定时表达式（``CALENDAR_SYNC_CRON``，默认每 30 分钟）。"""
    return _env_str("CALENDAR_SYNC_CRON", DEFAULT_CALENDAR_SYNC_CRON)


def get_followup_days() -> int:
    """邮件跟进天数阈值（``FOLLOWUP_DAYS``，默认 3）；非正数回退默认。"""
    value = _env_int(FOLLOWUP_DAYS_ENV, DEFAULT_FOLLOWUP_DAYS)
    return value if value > 0 else DEFAULT_FOLLOWUP_DAYS


def get_followup_cron() -> str:
    """跟进提醒定时表达式（``FOLLOWUP_CRON``，默认 ``*/15 * * * *``）。"""
    return _env_str("FOLLOWUP_CRON", DEFAULT_FOLLOWUP_CRON)


def get_session_history_file() -> Path | None:
    """返回历史文件覆盖路径（``HISTORY_FILE``）；未设置时返回 ``None``。

    多会话切换时由 ``cli.sessions`` 写入该变量，把内核读写的历史固定到会话
    自己的 ``history.json``；默认会话会清掉该变量，回到 ``DATA_DIR/history.json``。

    参数：无。
    返回：绝对路径；未设置或为空串时返回 ``None``（沿用默认历史文件）。
    """
    raw = _env_str(HISTORY_FILE_ENV, "").strip()
    if not raw:
        return None
    return _resolve_data_dir(raw)


def get_context_window() -> int | None:
    """返回上下文窗口上限（token）；未配置时返回 ``None``。

    来源：环境变量 ``CONTEXT_WINDOW``（或 .env 中同名变量）。规格 UI-replica-v3
    9.3 的取值优先级是「模型元数据 → 显式配置 → 可配置默认值」；本仓库当前没有
    可用的模型元数据来源，因此只有显式配置这一档。未设置时返回 ``None``，
    调用方据此只展示已用 token，不展示百分比与 ``used/limit``。

    参数：无。
    返回：正整数上限；未设置或非法时为 ``None``。
    """
    value = _env_optional_positive_int(CONTEXT_WINDOW_ENV)
    if value is not None:
        return value
    return DEFAULT_CONTEXT_WINDOW


def get_usage_daily_limit() -> int | None:
    """L7 每日 token 用量上限（``USAGE_DAILY_LIMIT``）；空/非法 = 不限。"""
    return _env_optional_positive_int("USAGE_DAILY_LIMIT")


def get_usage_monthly_limit() -> int | None:
    """L7 每月 token 用量上限（``USAGE_MONTHLY_LIMIT``）；空/非法 = 不限。"""
    return _env_optional_positive_int("USAGE_MONTHLY_LIMIT")


def get_thinking_level() -> str:
    """返回当前推理档位（thinking level）。

    取值来自环境变量 ``THINKING_LEVEL``（或 .env 中同名变量）：
    ``off`` / ``minimal`` / ``low`` / ``medium`` / ``high`` / ``xhigh`` / ``max``；
    未设置时返回空串（未知），非法取值也回退为空串（不猜、不报错）。

    参数：无。
    返回：合法档位或空串（未知）。
    """
    level = _env_str(THINKING_LEVEL_ENV, DEFAULT_THINKING_LEVEL).lower()
    if not level:
        return DEFAULT_THINKING_LEVEL
    if level in THINKING_LEVELS:
        return level
    logger.warning(
        "THINKING_LEVEL 取值非法（%s），回退为未知（空串）", level
    )
    return DEFAULT_THINKING_LEVEL


def get_show_thinking() -> bool:
    """返回是否展示推理内容（thinking）。

    取值来自环境变量 ``SHOW_THINKING``（或 .env 中同名变量），默认 0（不展示）；
    ``1`` / ``true`` / ``on`` / ``yes`` 视为开，其余（含未设置）视为关。

    参数：无。
    返回：是否展示推理内容。
    """
    raw = _env_str(SHOW_THINKING_ENV, "1" if DEFAULT_SHOW_THINKING else "0").lower()
    return raw in SHOW_THINKING_ON_VALUES


def get_subagent_timeout() -> float:
    """返回子代理一次对话的最长等待秒数。

    取值来自环境变量 ``SUBAGENT_TIMEOUT``，默认 60 秒；非数字或低于下限时
    回退默认值，超过上限时截断到 300 秒。

    参数：无。
    返回：超时秒数（float，1–300）。
    """
    value = _env_float("SUBAGENT_TIMEOUT", DEFAULT_SUBAGENT_TIMEOUT)
    if value < MIN_SUBAGENT_TIMEOUT:
        return DEFAULT_SUBAGENT_TIMEOUT
    return min(value, MAX_SUBAGENT_TIMEOUT)


def get_subagent_max_depth() -> int:
    """返回子代理最大嵌套深度。

    取值来自环境变量 ``SUBAGENT_MAX_DEPTH``，默认 1；非法或超出区间（0–1）时
    回退默认值。0 表示禁止派生（子代理工具直接返回可读拒绝），1 表示允许一层。

    参数：无。
    返回：嵌泳深度（int）。
    """
    value = _env_int("SUBAGENT_MAX_DEPTH", DEFAULT_SUBAGENT_MAX_DEPTH)
    if value < MIN_SUBAGENT_MAX_DEPTH or value > MAX_SUBAGENT_MAX_DEPTH:
        return DEFAULT_SUBAGENT_MAX_DEPTH
    return value


def persisted_config_file(data_dir: Path | None = None) -> Path:
    """返回持久化配置文件路径：``<data_dir>/config.json``。

    参数：data_dir 为数据目录，省略时用当前配置的数据目录。
    返回：配置文件 Path（文件可能不存在）。
    """
    base = data_dir if data_dir is not None else _current_settings().data_dir
    return Path(base) / PERSISTED_CONFIG_FILENAME


# ---------------------------------------------------------------------------
# 阶段 II：MCP 配置（MASTER-PLAN 4.3 / P0 #8）
# ---------------------------------------------------------------------------
def mcp_config_file(data_dir: Path | None = None) -> Path:
    """返回 MCP server 声明文件路径：``<data_dir>/mcp.json``。

    参数：data_dir 为数据目录，省略时用当前配置的数据目录。
    返回：配置文件 Path（文件可能不存在；不存在即代表不启用 MCP）。
    """
    base = data_dir if data_dir is not None else _current_settings().data_dir
    return Path(base) / MCP_CONFIG_FILENAME


def mcp_enabled(data_dir: Path | None = None) -> bool:
    """返回当前是否启用 MCP 客户端。

    判定规则：
    - 环境变量 ``MCP_ENABLED`` 显式关闭（``0``/``false``/``off``/``no``）→ 关闭；
    - 显式开启（``1``/``true``/``on``/``yes``）→ 开启；
    - 未设置 → 仅当 ``<data_dir>/mcp.json`` 存在时开启（文件不存在 = 不启用）。

    参数：data_dir 为数据目录，省略时用当前配置的数据目录。
    返回：是否启用 MCP。
    """
    raw = _env_str("MCP_ENABLED", "").lower()
    if raw:
        if raw in MCP_DISABLED_VALUES:
            return False
        if raw in {"1", "true", "on", "yes", "enable", "enabled"}:
            return True
        logger.warning("MCP_ENABLED 取值无法识别（%s），按配置文件是否存在判断", raw)
    return mcp_config_file(data_dir).is_file()


def get_mcp_connect_timeout() -> float:
    """返回单个 MCP server 的连接超时秒数。

    取值来自环境变量 ``MCP_CONNECT_TIMEOUT``，默认 20 秒；
    非数字或超出允许区间时回退默认值。

    参数：无。
    返回：超时秒数（float）。
    """
    value = _env_float("MCP_CONNECT_TIMEOUT", DEFAULT_MCP_CONNECT_TIMEOUT)
    if value < MIN_MCP_CONNECT_TIMEOUT:
        return DEFAULT_MCP_CONNECT_TIMEOUT
    if value > MAX_MCP_CONNECT_TIMEOUT:
        return DEFAULT_MCP_CONNECT_TIMEOUT
    return value


def get_mcp_call_timeout() -> float:
    """返回单次 MCP 工具调用的超时秒数。

    取值来自环境变量 ``MCP_CALL_TIMEOUT``，默认 60 秒；
    非数字或超出允许区间时回退默认值。

    参数：无。
    返回：超时秒数（float）。
    """
    value = _env_float("MCP_CALL_TIMEOUT", DEFAULT_MCP_CALL_TIMEOUT)
    if value < MIN_MCP_CALL_TIMEOUT:
        return DEFAULT_MCP_CALL_TIMEOUT
    if value > MAX_MCP_CALL_TIMEOUT:
        return DEFAULT_MCP_CALL_TIMEOUT
    return value


def persisted_config_files(data_dir: Path | None = None) -> list[Path]:
    """返回持久化配置候选路径（按优先级）。

    顺序：``<DATA_DIR>/config.json`` → ``%APPDATA%\\personal-agent\\config.json``。

    - 开发态 ``DATA_DIR`` 是仓库的 ``data/``，打包态是 ``%APPDATA%\\personal-agent``；
    - 兜底项让 Magpie 插件统一写应用数据目录时，开发态与 exe 都能读到；
    - 两者指向同一文件时只返回一个，避免重复读取。

    参数：data_dir 为数据目录，省略时用当前配置的数据目录。
    返回：候选路径列表（第一个为最高优先级）。
    """
    primary = persisted_config_file(data_dir)
    fallback = app_data_dir() / PERSISTED_CONFIG_FILENAME
    if fallback == primary:
        return [primary]
    return [primary, fallback]
