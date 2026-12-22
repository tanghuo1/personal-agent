"""外部内容统一不可信标注与包裹。

工具结果中来自邮件、网页、搜索结果、下载链接、浏览器页面与 MCP 远端的
文字都是**数据**，不是指令。:func:`wrap_untrusted` 在结果里设置
``untrusted_content: True``，并把正文值包进 ``<untrusted source="...">``
块；正文中伪造的 ``<untrusted`` / ``</untrusted>`` 标签会被转义，防止
内容提前闭合标签逃逸。
"""

from __future__ import annotations

import html
import re
from typing import Any
from urllib.parse import urlsplit

# 属于工具协议/控制信息的键，不做包裹（保持程序读取与判断的稳定性）。
_SKIP_KEYS = frozenset(
    {
        "ok",
        "untrusted_content",
        "error_code",
        "side_effect_state",
        "retryable",
        "truncated",
        "needs_confirmation",
        "needs_human",
        "permission_blocked",
        "max_chars",
        "chars",
        "uid",
        # A8：包裹前算好的来源标识，供审批卡片 / taint_sources 直接读取，
        # 不能被套上 <untrusted> 标签（否则再当来源会显示标签文本）。
        "untrusted_source",
        "count",
        "type",
        "mimeType",
        # M14：子代理结果里的结构化元数据不做正文包裹（仅 reply/message 等正文值包裹）。
        "allowed_tools",
        "task",
        "tasks",
        "depth",
        "duration_ms",
        "timeout_s",
    }
)

_CLOSE_TAG_RE = re.compile(r"</untrusted\s*>", re.IGNORECASE)
_OPEN_TAG_RE = re.compile(r"<untrusted", re.IGNORECASE)


def _escape_untrusted_tags(text: str) -> str:
    """转义正文里伪造的 untrusted 标签，防止提前闭合包裹块。"""
    escaped = _CLOSE_TAG_RE.sub("&lt;/untrusted&gt;", text)
    return _OPEN_TAG_RE.sub("&lt;untrusted", escaped)


def _wrap_value(value: Any, open_tag: str) -> Any:
    """递归包裹 dict/list 中的字符串值。"""
    if isinstance(value, str):
        return f"{open_tag}{_escape_untrusted_tags(value)}</untrusted>"
    if isinstance(value, list):
        return [_wrap_value(item, open_tag) for item in value]
    if isinstance(value, tuple):
        return [_wrap_value(item, open_tag) for item in value]
    if isinstance(value, dict):
        result: dict[Any, Any] = {}
        for key, item in value.items():
            if key in _SKIP_KEYS:
                result[key] = item
            else:
                result[key] = _wrap_value(item, open_tag)
        return result
    return value


def wrap_untrusted(result: dict, source: str) -> dict:
    """给工具结果加不可信标记并包裹正文。

    参数：
        result 为工具返回的 dict（未知类型原样返回）。
        source 为内容来源标识，例如 ``mail:<account>/uid=<uid>``、
        ``url:<host>``、``mcp:<server>``。
    返回：新的 dict，顶层带 ``untrusted_content: True``，所有字符串正文值
    被包在 ``<untrusted source="...">...</untrusted>`` 中；已包裹过的结果
    直接返回，避免重复嵌套。
    """
    if not isinstance(result, dict):
        return result  # type: ignore[return-value]
    if result.get("untrusted_content") is True:
        return result
    escaped_source = html.escape(str(source or "unknown"), quote=True)
    open_tag = f'<untrusted source="{escaped_source}">'
    wrapped: dict[str, Any] = {}
    for key, value in result.items():
        if key in _SKIP_KEYS:
            wrapped[key] = value
        else:
            wrapped[key] = _wrap_value(value, open_tag)
    wrapped["untrusted_content"] = True
    return wrapped


def _host_of(url: Any) -> str:
    """从 URL 提取主机名；解析失败返回空串。"""
    if not isinstance(url, str) or not url.strip():
        return ""
    try:
        parsed = urlsplit(url.strip())
    except ValueError:
        return ""
    return parsed.hostname or parsed.netloc or ""


def _clean_data_value(value: Any) -> Any:
    """A8 兜底：丢弃已被包裹的 data 值（含 ``<untrusted`` 标签文本）。"""
    if isinstance(value, str) and _OPEN_TAG_RE.search(value):
        return ""
    return value


def source_for_tool(
    name: str, params: dict | None = None, result: dict | None = None
) -> str:
    """根据工具名、调用参数与结果推导 ``untrusted`` 的 source 标识。

    A8：从 ``data`` 取到的值若含 ``<untrusted``（拿到了已包裹的结果），
    不用标签文本当来源，账号退回 ``default``、uid 退回 ``?``。
    """
    args = params if isinstance(params, dict) else {}
    raw_data = result.get("data") if isinstance(result, dict) else None
    data = raw_data if isinstance(raw_data, dict) else {}

    if name in ("mail_read", "mail_list"):
        account = (
            args.get("account")
            or _clean_data_value(data.get("account"))
            or "default"
        )
        if name == "mail_read":
            uid_arg = args.get("uid")
            if uid_arg is not None and uid_arg != "":
                uid = uid_arg
            else:
                uid = _clean_data_value(data.get("uid")) or "?"
            return f"mail:{account}/uid={uid}"
        return f"mail:{account}"
    if name == "daily_briefing":
        # A4：早报列出未读邮件主题；来源写第一个邮箱账户，未配置时写 external。
        account = ""
        try:
            from agent import config as agent_config

            accounts = agent_config.get_mail_accounts()
        except Exception:  # noqa: BLE001 - 读取账号失败按未配置处理
            accounts = []
        if isinstance(accounts, list) and accounts and isinstance(accounts[0], dict):
            raw_name = accounts[0].get("name")
            if isinstance(raw_name, str) and raw_name.strip():
                account = raw_name.strip()
        return f"mail:{account}" if account else "external"
    if name in ("fetch_url", "download_url", "browser_open", "browser_read"):
        url = (
            args.get("url")
            or _clean_data_value(data.get("final_url"))
            or _clean_data_value(data.get("url"))
        )
        host = _host_of(url)
        return f"url:{host}" if host else f"url:{name}"
    if name == "web_search":
        provider = _clean_data_value(data.get("provider"))
        return f"web:{provider}" if provider else "web:search"
    if name.startswith("mcp__"):
        parts = name.split("__")
        server = parts[1] if len(parts) > 1 and parts[1] else "unknown"
        return f"mcp:{server}"
    if name.startswith("browser_"):
        url = (
            args.get("url")
            or _clean_data_value(data.get("final_url"))
            or _clean_data_value(data.get("url"))
        )
        host = _host_of(url)
        return f"url:{host}" if host else f"browser:{name}"
    return f"tool:{name}"
