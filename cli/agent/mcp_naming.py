"""MCP 工具命名与结果规范化（由 :mod:`agent.mcp_bridge` 集中 re-export）。"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable

from . import config
from .mcp_constants import (
    MAX_BINARY_INLINE_CHARS,
    MAX_TOOL_NAME_LENGTH,
    MCP_TOOL_PREFIX,
)

logger = logging.getLogger("agent.mcp_bridge")


# ---------------------------------------------------------------------------
# 工具命名与结果规范化
# ---------------------------------------------------------------------------
def _safe_segment(raw: str) -> str:
    """把任意名字规整成 OpenAI function 名允许的字符集。"""
    cleaned = re.sub(r"[^0-9A-Za-z_-]+", "_", str(raw or "")).strip("_")
    return cleaned or "unnamed"


def tool_full_name(server_name: str, tool_name: str) -> str:
    """生成 MCP 工具的注册名：``mcp__<server>__<tool>``。

    参数：server_name 为 server 名，tool_name 为 MCP 侧工具名。
    返回：符合 OpenAI function 名约束的注册名（长度不超过 64）。
    """
    server = _safe_segment(server_name)
    tool = _safe_segment(tool_name)
    prefix_len = len(MCP_TOOL_PREFIX) + len(server) + 2
    budget = MAX_TOOL_NAME_LENGTH - prefix_len
    if budget < 1:
        server = server[: max(1, MAX_TOOL_NAME_LENGTH - len(MCP_TOOL_PREFIX) - 3)]
        budget = max(1, MAX_TOOL_NAME_LENGTH - len(MCP_TOOL_PREFIX) - len(server) - 2)
    return f"{MCP_TOOL_PREFIX}{server}__{tool[:budget]}"


def _normalize_schema(schema: Any) -> dict[str, Any]:
    """把 MCP 的 inputSchema 规整成工具注册表要求的 object schema。"""
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    normalized = dict(schema)
    normalized.setdefault("type", "object")
    if not isinstance(normalized.get("properties"), dict):
        normalized["properties"] = {}
    return normalized


def _block_payload(block: Any) -> dict[str, Any]:
    """把内容块转成可 JSON 序列化的字典。"""
    dump = getattr(block, "model_dump", None)
    if callable(dump):
        try:
            payload = dump(mode="json")
        except Exception:
            payload = None
        if isinstance(payload, dict):
            return payload
    return {}


def _normalize_block(block: Any) -> dict[str, Any]:
    """把一个 MCP 内容块规整成 ``{"type", ...}`` 形式。"""
    block_type = str(getattr(block, "type", "text") or "text")
    text = getattr(block, "text", None)
    if isinstance(text, str):
        return {"type": block_type, "text": text}
    payload = _block_payload(block)
    if block_type in {"image", "audio"}:
        raw = str(payload.get("data") or "")
        return {
            "type": block_type,
            "mimeType": str(payload.get("mimeType") or getattr(block, "mimeType", "") or ""),
            "data": raw[:MAX_BINARY_INLINE_CHARS],
            "truncated": len(raw) > MAX_BINARY_INLINE_CHARS,
        }
    return {"type": block_type, "data": payload}


def normalize_tool_result(result: Any, display_name: str) -> dict[str, Any]:
    """把 MCP 的调用结果规范成 ``{"ok", "data", "message"}``。

    参数：result 为 SDK 的 ``CallToolResult``；display_name 为注册名（用于提示）。
    返回：统一结构的结果字典；``data.content`` 为规整后的内容块列表。
    """
    blocks = list(getattr(result, "content", []) or [])
    content = [_normalize_block(block) for block in blocks]
    data: dict[str, Any] = {"content": content}
    structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict):
        data["structured"] = structured
    is_error = bool(getattr(result, "isError", False))
    text = "\n".join(
        str(item.get("text") or "")
        for item in content
        if item.get("type") == "text" and item.get("text")
    )
    if is_error:
        # 远端已处理调用并返回 isError：它可能执行了一部分副作用。MCP 工具
        # 一律按 mutating 注册，因此必须标 unknown 且禁止整轮重试重放。
        data["error_code"] = "mcp_error"
        data["retryable"] = False
        data["side_effect_state"] = "unknown"
        message = f"{display_name} 返回错误"
        if text:
            message = f"{message}：{text[:500]}"
        return {"ok": False, "data": data, "message": message}
    return {"ok": True, "data": data, "message": f"{display_name} 执行成功"}


def _make_handler(
    connection: "_ServerConnection", tool_name: str, display_name: str
) -> Callable[[dict], dict]:
    """生成 MCP 工具的 handler：调用 SDK 并规范结果。"""

    def handler(params: dict) -> dict:
        arguments = params if isinstance(params, dict) else {}
        timeout = config.get_mcp_call_timeout()
        try:
            result = connection.request(
                lambda session: session.call_tool(tool_name, dict(arguments)),
                timeout=timeout,
            )
        except Exception as exc:
            # 远端调用可能已在 server 上执行（超时/传输中断）或状态未知：
            # 一律标 unknown 且 retryable=False，避免整轮重试重放副作用。
            # MCP 工具默认按 mutating 处理，不依据 server 自述的只读标注。
            error_code = (
                "mcp_timeout" if isinstance(exc, TimeoutError) else "mcp_transport_error"
            )
            logger.warning(
                "MCP 工具调用失败：%s（%s，%s）", display_name, error_code, exc
            )
            return {
                "ok": False,
                "data": {
                    "error_code": error_code,
                    "retryable": False,
                    "side_effect_state": "unknown",
                },
                "message": f"MCP 工具 {display_name} 调用失败：{exc}",
            }
        return normalize_tool_result(result, display_name)

    return handler
