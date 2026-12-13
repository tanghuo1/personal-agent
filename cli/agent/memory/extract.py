"""从对话中自动提炼长期事实（阶段 C′ M1）。

一轮对话走到终态后，若本轮新增消息数达到阈值，就用主对话同一
provider/model 发起一次非流式 LLM 调用，让模型输出：

    {"facts": ["一句话事实", "..."]}

提炼范围只包括：用户偏好、明确决定、项目上下文、约定；
临时状态（正在读哪个文件、下一步做什么）不提炼。

约束：
- 失败一律静默（``try/except`` + ``logger.warning``），绝不影响主对话；
- 去重：与 ``memory.json`` 现有事实按「去空白 + 去标点 + 转小写」比较，
  完全相同或互为子串即跳过；
- 写入复用 :func:`agent.memory.facts.add_fact`，保持 ``fact_NNN`` 递增。
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from typing import Any, Callable

from .. import config
from .facts import add_fact, list_facts

logger = logging.getLogger(__name__)

# 提炼提示词：只列可长期复用的事实，排除临时执行状态。
_EXTRACT_SYSTEM_PROMPT = (
    "你负责从对话中提炼可以被长期记住的事实。只提炼以下四类：\n"
    "1) 用户偏好（称呼、语气、工具/技术选型倾向）；\n"
    "2) 明确决定（用户确认过的方案、结论、选型）；\n"
    "3) 项目上下文（项目性质、技术栈、目录约定、关键约束）；\n"
    "4) 约定（代码规范、流程要求、协作方式）。\n"
    "不要提炼临时状态：正在读哪个文件、下一步要做什么、一次性的命令输出、\n"
    "寒暄和闲聊内容。每条事实用一句话完整表述，不要带“用户说/模型说”前缀。\n"
    "只输出 JSON，不要解释：{\"facts\": [\"事实1\", \"事实2\"]}；\n"
    "没有可提炼内容时输出 {\"facts\": []}。"
)

# 单条消息与整段对话的截断上限，避免提炼请求本身撑爆上下文。
_MESSAGE_CHAR_LIMIT = 500
_CONVERSATION_CHAR_LIMIT = 6000

# JSON 代码围栏（```json ... ```）。
_FENCE_PATTERN = re.compile(r"^```[a-zA-Z]*\s*|\s*```$", re.MULTILINE)


def normalize_fact_text(text: Any) -> str:
    """归一化事实文本：去掉空白与标点并转小写，用于去重比较。"""
    raw = str(text or "").lower()
    kept = [
        ch
        for ch in raw
        if not ch.isspace() and not unicodedata.category(ch).startswith("P")
    ]
    return "".join(kept)


def is_duplicate(candidate: str, existing: list[str]) -> bool:
    """候选事实是否与现有事实重复（相同或互为子串）。"""
    target = normalize_fact_text(candidate)
    if not target:
        return True
    for item in existing:
        current = normalize_fact_text(item)
        if not current:
            continue
        if target == current or target in current or current in target:
            return True
    return False


def _message_text(message: Any) -> str:
    """从消息对象/字典中取文本内容。"""
    if isinstance(message, dict):
        content = message.get("content")
    else:
        content = getattr(message, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and part.get("text")
        ]
        return "".join(parts)
    return ""


def _conversation_block(messages: list[dict[str, Any]]) -> str:
    """把本轮消息压成提炼用的对话文本（逐条截断、整体截断）。"""
    lines: list[str] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "")
        if role not in ("user", "assistant"):
            continue
        text = _message_text(message).strip()
        if not text:
            continue
        if len(text) > _MESSAGE_CHAR_LIMIT:
            text = text[:_MESSAGE_CHAR_LIMIT] + "…"
        label = "用户" if role == "user" else "助理"
        lines.append(f"{label}：{text}")
    block = "\n".join(lines)
    if len(block) > _CONVERSATION_CHAR_LIMIT:
        block = block[-_CONVERSATION_CHAR_LIMIT:]
    return block


def _parse_facts(reply: Any, max_facts: int) -> list[str]:
    """解析模型输出中的 ``facts`` 数组；格式异常时返回空列表。"""
    text = _message_text(reply).strip()
    if not text:
        return []
    cleaned = _FENCE_PATTERN.sub("", text).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end <= start:
        logger.warning("事实提炼输出不是 JSON 对象，已忽略")
        return []
    try:
        data = json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError as exc:
        logger.warning("事实提炼 JSON 解析失败，已忽略：%s", exc)
        return []
    if not isinstance(data, dict):
        return []
    raw_items = data.get("facts")
    if not isinstance(raw_items, list):
        return []

    facts: list[str] = []
    for item in raw_items:
        text_item = str(item or "").strip()
        if text_item:
            facts.append(text_item)
        if len(facts) >= max_facts:
            break
    return facts


def extract_facts(
    turn_messages: list[dict[str, Any]],
    *,
    model: str | None = None,
    llm_call: Callable[..., Any] | None = None,
    max_facts: int | None = None,
) -> list[dict]:
    """发起一次提炼调用并写入新事实（不做开关/阈值判断）。

    参数：
        turn_messages 为本轮新增消息；
        model 为模型名（与主对话一致；``None`` 时由 llm 自行解析）；
        llm_call 为可注入的调用函数，默认使用 ``agent.llm.chat``；
        max_facts 为最多写入条数，``None`` 时读配置。
    返回：实际写入的事实条目列表；失败或没有新事实时为空列表。
    """
    limit = (
        max(1, int(max_facts))
        if max_facts is not None
        else max(1, config.get_memory_autoextract_max_facts())
    )
    conversation = _conversation_block(turn_messages)
    if not conversation:
        return []

    if llm_call is None:
        # 延迟导入：保持与主对话同一调用通道，同时避免包级循环导入。
        from .. import llm

        llm_call = llm.chat

    request = [
        {"role": "system", "content": _EXTRACT_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": f"对话内容如下：\n{conversation}\n\n请提炼长期事实。",
        },
    ]
    reply = llm_call(request, model=model, tools=None, stream=False)

    candidates = _parse_facts(reply, limit)
    if not candidates:
        return []

    existing = [str(item.get("text") or "") for item in list_facts()]
    added: list[dict] = []
    for candidate in candidates:
        if is_duplicate(candidate, existing):
            logger.info("事实已存在，跳过：%s", candidate[:60])
            continue
        entry = add_fact(candidate)
        existing.append(entry["text"])
        added.append(entry)
    if added:
        logger.info("自动提炼写入 %d 条事实", len(added))
    return added


def maybe_extract_facts(
    turn_messages: list[dict[str, Any]],
    *,
    model: str | None = None,
    llm_call: Callable[..., Any] | None = None,
) -> list[dict]:
    """按配置决定是否提炼：关闭或消息数不足时直接返回。

    任何异常都被吞掉并记 WARNING，调用方（主对话）不受影响。
    """
    try:
        if not config.get_memory_autoextract_enabled():
            return []
        min_turns = max(1, int(config.get_memory_autoextract_min_turns()))
        if len(turn_messages or []) < min_turns:
            logger.debug(
                "本轮消息 %d 条，低于事实提炼阈值 %d，跳过",
                len(turn_messages or []),
                min_turns,
            )
            return []
        return extract_facts(turn_messages, model=model, llm_call=llm_call)
    except Exception as exc:  # noqa: BLE001 - 提炼失败不得影响主对话
        logger.warning("事实自动提炼失败（已忽略）：%s", exc, exc_info=True)
        return []
