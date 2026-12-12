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


# 技能段由 ``agent.skills`` 追加在系统提示末尾；按这些标记切出末尾段做估算。
# 不导入 ``agent.skills``：该模块“导入即安装”，审计不应产生副作用。
_SKILLS_SECTION_MARKERS = ("\n\n[可用技能]", "\n\n[已加载技能 ")


def _skills_section_chars(messages: list[dict[str, Any]]) -> int:
    """估算系统提示中技能段的字符数；没有技能段时返回 0。

    技能清单与一次性加载的技能正文都追加在系统提示末尾，标记之后的内容
    都计入技能段；字符数只用于 token 估算，不改变消息本身。
    """
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "system":
            continue
        content = message.get("content")
        if not isinstance(content, str):
            continue
        starts = []
        for marker in _SKILLS_SECTION_MARKERS:
            index = content.rfind(marker)
            if index >= 0:
                starts.append(index + len("\n\n"))
        if starts:
            return len(content) - min(starts)
    return 0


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
        "skills": int, "free": int|None}, "messageCount": int, "toolCount": int}``。
        ``skills`` 是 system 中技能段的估算值（已包含在 ``system`` 内），
        只作展示，不重复计入 ``totalEstimated``。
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
        # 技能段已并入 system；单独估算供前端展示，不重复计入 total。
        "skills": estimate_tokens_from_chars(_skills_section_chars(messages)),
    }
    total = (
        categories["system"] + categories["messages"] + categories["tools"]
    )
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
