"""MCP prompt 清单与调用（由 :mod:`agent.mcp_bridge` 集中 re-export）。"""

from __future__ import annotations

import logging
from typing import Any

from . import config
from .mcp_constants import MCP_PROMPT_COMMAND_PREFIX, PROMPT_ERROR_PREFIX
from .mcp_naming import _safe_segment

logger = logging.getLogger("agent.mcp_bridge")


# ---------------------------------------------------------------------------
# MCP prompts（MASTER-PLAN 4.3：list_prompts / get_prompt）
# ---------------------------------------------------------------------------
def _normalize_prompt_argument(argument: Any) -> dict[str, Any]:
    """把一个 MCP prompt 参数规整成 ``{"name", "description", "required"}``。

    参数：argument 为 SDK 的 ``PromptArgument`` 或等价的字典。
    返回：规整后的参数字典（缺名字时名字为空串）。
    """
    name = getattr(argument, "name", None)
    description = getattr(argument, "description", None)
    required = getattr(argument, "required", None)
    if isinstance(argument, dict):
        name = argument.get("name") if name is None else name
        description = argument.get("description") if description is None else description
        required = argument.get("required") if required is None else required
    return {
        "name": str(name or "").strip(),
        "description": str(description or "").strip(),
        "required": bool(required),
    }


def _normalize_prompt(prompt: Any, server_name: str) -> dict[str, Any] | None:
    """把 MCP 的 prompt 条目规整成统一字典。

    参数：prompt 为 SDK 的 ``Prompt``（或等价字典）；server_name 为所属 server。
    返回：``{"server", "name", "title", "description", "arguments"}``；
          条目缺少名字时返回 ``None``（丢弃）。
    """
    name = getattr(prompt, "name", None)
    title = getattr(prompt, "title", None)
    description = getattr(prompt, "description", None)
    raw_arguments = getattr(prompt, "arguments", None)
    if isinstance(prompt, dict):
        name = prompt.get("name") if name is None else name
        title = prompt.get("title") if title is None else title
        description = prompt.get("description") if description is None else description
        raw_arguments = prompt.get("arguments") if raw_arguments is None else raw_arguments
    prompt_name = str(name or "").strip()
    if not prompt_name:
        return None
    arguments = [
        _normalize_prompt_argument(item) for item in (raw_arguments or [])
    ]
    return {
        "server": str(server_name),
        "name": prompt_name,
        "title": str(title or "").strip(),
        "description": str(description or "").strip(),
        "arguments": arguments,
    }


def prompt_command_name(server_name: Any, prompt_name: Any) -> str:
    """生成 prompt 的斜杠命令名：``mcp__<server>__<prompt>``。

    参数：server_name 为 server 名，prompt_name 为 MCP 侧的 prompt 名。
    返回：命令名（不带前导斜杠；非法字符按工具命名规则清洗）。
    """
    server = _safe_segment(server_name)
    prompt = _safe_segment(prompt_name)
    return f"{MCP_PROMPT_COMMAND_PREFIX}{server}__{prompt}"


def _load_server_prompts(connection: "_ServerConnection") -> list[dict[str, Any]]:
    """拉取并缓存某个 server 的 prompt 清单。

    server 未实现 prompts 能力（老版本 SDK / 纯工具型 server）时按空清单处理，
    **不会**把 server 标为离线——工具能力才是 MCP 的必需项，prompts 是增强项。

    参数：connection 为已在线的连接。
    返回：规整后的 prompt 字典列表（同时写入 ``connection.prompts``）。
    """
    try:
        listing = connection.request(
            lambda session: session.list_prompts(), timeout=connection.timeout
        )
    except Exception as exc:  # noqa: BLE001 - 不支持 prompts 的 server 按空处理
        logger.debug(
            "MCP server 列出 prompts 失败（按空清单处理）：%s（%s）",
            connection.name,
            exc,
        )
        connection.prompts = []
        connection.prompts_loaded = True
        return []

    raw = getattr(listing, "prompts", None)
    if raw is None and isinstance(listing, dict):
        raw = listing.get("prompts")
    prompts: list[dict[str, Any]] = []
    for item in list(raw or []):
        normalized = _normalize_prompt(item, connection.name)
        if normalized is not None:
            prompts.append(normalized)
    connection.prompts = prompts
    connection.prompts_loaded = True
    return prompts


def list_prompts(refresh: bool = False) -> list[dict[str, Any]]:
    """聚合各 MCP server 的 prompt 清单。

    参数：refresh 为 True 时强制重新向 server 拉取（默认用初始化时的缓存）。
    返回：``[{"server", "name", "title", "description", "arguments"}, ...]``；
          离线 server 被跳过（不产生条目）。
    """
    from . import mcp_bridge as _mb

    with _mb._STATE_LOCK:
        connections = list(_mb._CONNECTIONS.values())
    result: list[dict[str, Any]] = []
    for connection in connections:
        if connection.status != "online":
            continue
        prompts = connection.prompts
        if refresh or not connection.prompts_loaded:
            prompts = _load_server_prompts(connection)
        result.extend(dict(item) for item in prompts)
    return result


def find_prompt(server: str, name: str) -> dict[str, Any] | None:
    """按 server + prompt 名查找 prompt 条目（大小写不敏感）。

    参数：server 为 server 名；name 为 prompt 名。
    返回：匹配的 prompt 字典；找不到返回 ``None``。
    """
    server_key = str(server or "").strip().lower()
    name_key = str(name or "").strip().lower()
    from . import mcp_bridge as _mb

    for item in _mb.list_prompts():
        if str(item.get("server") or "").strip().lower() != server_key:
            continue
        if str(item.get("name") or "").strip().lower() == name_key:
            return item
    return None


def _prompt_content_text(content: Any) -> str:
    """把一条 prompt 消息的 content 拼成纯文本。

    参数：content 可能是 ``TextContent``、字典或内容块列表。
    返回：文本（没有可读文本时为空串）。
    """
    if content is None:
        return ""
    text = getattr(content, "text", None)
    if isinstance(text, str):
        return text
    if isinstance(content, dict):
        raw = content.get("text")
        return raw if isinstance(raw, str) else ""
    if isinstance(content, (list, tuple)):
        parts = [_prompt_content_text(item) for item in content]
        return "\n".join(part for part in parts if part)
    return ""


def _render_prompt_messages(result: Any) -> str:
    """把 ``get_prompt`` 的结果拼成纯文本。

    规则：逐条消息取文本内容；``role`` 非 ``user`` 时加 ``[role]`` 前缀；
    消息之间用空行分隔。
    """
    messages = getattr(result, "messages", None)
    if messages is None and isinstance(result, dict):
        messages = result.get("messages")
    parts: list[str] = []
    for message in list(messages or []):
        content = getattr(message, "content", None)
        if content is None and isinstance(message, dict):
            content = message.get("content")
        text = _prompt_content_text(content)
        if not text.strip():
            continue
        role = getattr(message, "role", None)
        if role is None and isinstance(message, dict):
            role = message.get("role")
        role = str(role or "").strip()
        if role and role != "user":
            parts.append(f"[{role}]\n{text.strip()}")
        else:
            parts.append(text.strip())
    return "\n\n".join(parts)


def get_prompt(
    server: str, name: str, arguments: dict[str, Any] | None = None
) -> str:
    """取回一个 MCP prompt 并把 messages 拼成纯文本。

    参数：server 为 server 名；name 为 prompt 名；arguments 为 prompt 参数表
          （缺省为空表）。
    返回：messages 拼成的纯文本；失败时返回以 :data:`PROMPT_ERROR_PREFIX`
          开头的可读错误（不抛异常）。
    """
    server_name = str(server or "").strip()
    prompt_name = str(name or "").strip()
    if not server_name:
        return f"{PROMPT_ERROR_PREFIX}：未指定 MCP server。"
    if not prompt_name:
        return f"{PROMPT_ERROR_PREFIX}：未指定 prompt 名。"

    from . import mcp_bridge as _mb

    with _mb._STATE_LOCK:
        connection = _mb._CONNECTIONS.get(server_name)
        if connection is None:
            connection = next(
                (
                    item
                    for item in _mb._CONNECTIONS.values()
                    if item.name.lower() == server_name.lower()
                ),
                None,
            )
    if connection is None:
        return f"{PROMPT_ERROR_PREFIX}：未找到 MCP server「{server_name}」。"
    if connection.status != "online":
        detail = connection.error or "未连接"
        return (
            f"{PROMPT_ERROR_PREFIX}：server「{connection.name}」当前离线（{detail}）。"
        )

    params = dict(arguments) if isinstance(arguments, dict) else {}
    timeout = config.get_mcp_call_timeout()
    try:
        result = connection.request(
            lambda session: session.get_prompt(prompt_name, params),
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001 - 失败转可读错误
        logger.warning(
            "MCP prompt 调用失败：%s/%s（%s）", connection.name, prompt_name, exc
        )
        return (
            f"{PROMPT_ERROR_PREFIX}：{connection.name}/{prompt_name} 调用失败：{exc}"
        )

    text = _render_prompt_messages(result)
    if not text.strip():
        return f"{PROMPT_ERROR_PREFIX}：{connection.name}/{prompt_name} 返回了空内容。"
    return text


def prompt_command_entries() -> list[tuple[str, str, str]]:
    """``/mcp__<server>__<prompt>`` 形式的命令候选（供补全表注入）。

    返回：``[(命令名, 说明, 来源标记), ...]``；MCP 不可用时返回空列表。
    """
    entries: list[tuple[str, str, str]] = []
    from . import mcp_bridge as _mb

    for item in _mb.list_prompts():
        command = prompt_command_name(item.get("server"), item.get("name"))
        description = (
            item.get("description")
            or item.get("title")
            or f"MCP prompt {item.get('name')}"
        )
        entries.append((command, str(description), "mcp"))
    return entries
