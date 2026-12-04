"""上下文占用估算：给桌面审计面板提供可解释的分类数据。

这里不依赖具体 tokenizer；用字符数 / 4 做一个明确标注 ``estimated`` 的近似值，
避免把估算写成精确用量。前端必须显示“估算”标识。
"""

from __future__ import annotations

import json
from typing import Any

# 经验近似：4 个字符约 1 token；中文会偏保守，但只用于分类占比。
CHARS_PER_TOKEN = 4


def estimate_tokens(text: str) -> int:
    """按字符数估算 token；空文本为 0。"""
    return estimate_tokens_from_chars(len(text))


def estimate_tokens_from_chars(chars: int) -> int:
    """按字符数估算 token；非正数为 0。"""
    if chars <= 0:
        return 0
    return (chars + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN


def _message_text(message: Any) -> str:
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if content is None:
        return ""
    try:
        return json.dumps(content, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(content)


def build_context_snapshot(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    *,
    context_window: int | None = None,
) -> dict[str, Any]:
    """生成上下文分类快照。

    参数：
        messages 为本次请求的 OpenAI 消息列表；
        tools 为 function calling schema 列表（可为空）；
        context_window 为模型窗口（未知时传 None）。
    返回：
        ``{"estimated": True, "totalEstimated": int, "contextWindow": int|None,
        "categories": {"system": int, "messages": int, "tools": int,
        "skills": 0, "free": int|None}, "messageCount": int, "toolCount": int}``。
    """
    system_chars = 0
    message_chars = 0
    message_count = 0
    for message in messages:
        text = _message_text(message)
        if not isinstance(text, str):
            continue
        message_count += 1
        if isinstance(message, dict) and message.get("role") == "system":
            system_chars += len(text)
        else:
            message_chars += len(text)

    tool_chars = 0
    tool_count = 0
    if isinstance(tools, list):
        tool_count = len(tools)
        try:
            tool_chars = len(json.dumps(tools, ensure_ascii=False))
        except (TypeError, ValueError):
            tool_chars = 0

    categories = {
        "system": estimate_tokens_from_chars(system_chars),
        "messages": estimate_tokens_from_chars(message_chars),
        "tools": estimate_tokens_from_chars(tool_chars),
        # skills 目前拼在 system prompt 内，没有单独边界；保留 0 并让前端注明。
        "skills": 0,
    }
    total = sum(categories.values())
    window = context_window if isinstance(context_window, int) and context_window > 0 else None
    categories["free"] = max(0, window - total) if window is not None else None
    return {
        "estimated": True,
        "totalEstimated": total,
        "contextWindow": window,
        "categories": categories,
        "messageCount": message_count,
        "toolCount": tool_count,
    }
