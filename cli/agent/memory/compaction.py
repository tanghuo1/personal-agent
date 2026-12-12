"""确定性上下文压缩：token 预算 + 抽取式摘要（不调用模型）。

策略：
- ``token_budget <= 0`` 或估算总量未超预算：原样返回（``summary=None``）；
- 超预算：保留最近 ``keep_recent`` 条原文，更旧的折叠成一段抽取式摘要；
- 单条正文超过 :data:`HISTORY_ENTRY_MAX_CHARS` 时做中间截断（保留首尾）。

token 估算复用 :func:`agent.context_audit.estimate_tokens`（字符数 / 4），
不引入 tokenizer；坏 entry 静默跳过，绝不抛异常。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..context_audit import estimate_tokens

#: 单条历史正文的最大字符数；超过时中间截断，保留前 2000 + 后 600 字。
HISTORY_ENTRY_MAX_CHARS = 4000
#: 摘要头之后最多列多少条旧记录；超出部分只报省略数量。
MAX_SUMMARY_LINES = 40
#: 摘要里 user / assistant 各自保留的字符数。
SUMMARY_USER_CHARS = 200
SUMMARY_ASSISTANT_CHARS = 160


@dataclass(frozen=True)
class CompactionResult:
    """一次压缩的结果。"""

    entries: list[dict[str, Any]]
    summary: str | None
    dropped: int
    tokens_before: int
    tokens_after: int


def _valid_entries(entries: Any) -> list[dict[str, Any]]:
    """过滤坏 entry：非 dict、缺 role、content 非 str 一律跳过。"""
    valid: list[dict[str, Any]] = []
    if not isinstance(entries, list):
        return valid
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        role = entry.get("role")
        content = entry.get("content")
        if not isinstance(role, str) or not role.strip():
            continue
        if not isinstance(content, str):
            continue
        valid.append(entry)
    return valid


def _count_tokens(entries: list[dict[str, Any]]) -> int:
    return sum(estimate_tokens(str(entry.get("content") or "")) for entry in entries)


def _truncate_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """单条正文超长时中间截断：前 2000 + 标记 + 后 600。"""
    content = str(entry.get("content") or "")
    if len(content) <= HISTORY_ENTRY_MAX_CHARS:
        return entry
    head = content[:2000]
    tail = content[-600:]
    removed = len(content) - len(head) - len(tail)
    updated = dict(entry)
    updated["content"] = f"{head}\n…（已截断 {removed} 字）…\n{tail}"
    return updated


def _summary_line(entry: dict[str, Any]) -> str:
    role = str(entry.get("role") or "")
    content = " ".join(str(entry.get("content") or "").split())
    limit = SUMMARY_ASSISTANT_CHARS if role == "assistant" else SUMMARY_USER_CHARS
    snippet = content[:limit]
    return f"- {role}: {snippet}" if snippet else f"- {role}:（空）"


def _build_summary(old_entries: list[dict[str, Any]]) -> str:
    total = len(old_entries)
    header = f"以下是更早对话的摘要（共 {total} 条，已省略原文）"
    # 保留离最近原文更近的一段旧记录；更早的只报数量。
    shown = old_entries[-MAX_SUMMARY_LINES:]
    omitted = total - len(shown)
    lines = [header]
    lines.extend(_summary_line(entry) for entry in shown)
    if omitted > 0:
        lines.append(f"…另省略 {omitted} 条")
    return "\n".join(lines)


def compact_history(
    entries: Any,
    *,
    token_budget: int,
    keep_recent: int,
) -> CompactionResult:
    """按 token 预算压缩历史。

    参数：
        entries 为历史条目列表（``{"role", "content", ...}``）。
        token_budget 为估算 token 上限；``<= 0`` 表示关闭压缩、原样返回。
        keep_recent 为保留最近多少条原文（负数按 0 处理）。
    返回：:class:`CompactionResult`；坏 entry 静默跳过，不抛异常。
    """
    if not isinstance(token_budget, int) or isinstance(token_budget, bool):
        token_budget = 0
    if token_budget <= 0:
        # 明确关闭：不做任何清洗/截断，保证行为与旧版完全一致。
        tokens = _count_tokens(_valid_entries(entries))
        return CompactionResult(
            entries=entries if isinstance(entries, list) else [],
            summary=None,
            dropped=0,
            tokens_before=tokens,
            tokens_after=tokens,
        )

    valid = _valid_entries(entries)
    tokens_before = _count_tokens(valid)
    if tokens_before <= token_budget:
        return CompactionResult(
            entries=valid,
            summary=None,
            dropped=0,
            tokens_before=tokens_before,
            tokens_after=tokens_before,
        )

    keep = max(0, int(keep_recent)) if isinstance(keep_recent, int) else 0
    split_at = max(0, len(valid) - keep)
    old_entries = valid[:split_at]
    kept_entries = [_truncate_entry(entry) for entry in valid[split_at:]]
    summary = _build_summary(old_entries) if old_entries else None
    tokens_after = _count_tokens(kept_entries) + estimate_tokens(summary or "")
    return CompactionResult(
        entries=kept_entries,
        summary=summary,
        dropped=len(old_entries),
        tokens_before=tokens_before,
        tokens_after=tokens_after,
    )


__all__ = [
    "CompactionResult",
    "HISTORY_ENTRY_MAX_CHARS",
    "MAX_SUMMARY_LINES",
    "compact_history",
]
