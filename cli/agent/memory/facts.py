"""事实记忆读写（v4 阶段 I-D / MASTER-PLAN P0 #6）。

数据文件：``DATA_DIR/memory.json``，结构为条目数组，每条：

    {"id": "fact_001", "text": "正文", "created_at": "2026-12-01T10:00:00"}

被 :func:`update_fact` 改写过的条目会额外带 ``updated_at``（id 与 created_at
保持不变）。约定：
- 写入走 :func:`agent.memory.paths.write_json_atomic`（临时文件 + 原子替换）；
- 文件缺失或 JSON 损坏时降级为空列表，不向调用方抛异常；
- 条目按写入顺序追加，``id`` 取「现存最大编号 + 1」（保证新 id 不与现存条目
  重复）；删除最大编号后，该编号会被下一条新增复用——本模块不保存额外计数器；
- 系统提示只注入最近若干条、单条截断固定长度，避免把提示词撑爆。
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

from .paths import data_dir, now_iso, read_json, write_json_atomic

logger = logging.getLogger(__name__)

# 事实文件固定名（与 preferences.json / todos.json / history.json 同级）。
FACTS_FILENAME = "memory.json"

# 事实 id 形态：``fact_001``。
_FACT_ID_PATTERN = re.compile(r"^fact_(\d+)$")

# 系统提示注入上限：只取最近 N 条，单条正文最多 M 个字符。
PROMPT_FACT_LIMIT = 20
PROMPT_TEXT_LIMIT = 200

# 注入段落的标题（规格：``[长期记忆] …``）。
PROMPT_HEADER = "[长期记忆]"


# ---------------------------------------------------------------------------
# 路径与底层读写
# ---------------------------------------------------------------------------
def facts_path() -> Path:
    """事实记忆文件路径：``<DATA_DIR>/memory.json``。"""
    return data_dir() / FACTS_FILENAME


def _normalize(items: Any) -> list[dict]:
    """把原始 JSON 规整为事实条目数组：丢弃非 dict 与空正文条目。"""
    if not isinstance(items, list):
        logger.warning("事实记忆文件结构异常，按空列表处理")
        return []
    facts: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        facts.append(
            {
                "id": str(item.get("id") or ""),
                "text": text,
                "created_at": str(item.get("created_at") or ""),
                "updated_at": str(item.get("updated_at") or ""),
            }
        )
    return facts


def _normalize_id(fact_id: Any) -> str:
    """把用户输入的 id 规整为 ``fact_NNN``；无法识别时原样小写返回。

    支持 ``1`` / ``01`` / ``fact_1`` / ``FACT_01`` 等写法，
    便于 ``/memory forget 3`` 这类手输入。
    """
    raw = str(fact_id or "").strip()
    if not raw:
        return ""
    if raw.isdigit():
        return f"fact_{int(raw):03d}"
    match = _FACT_ID_PATTERN.match(raw.lower())
    if match:
        return f"fact_{int(match.group(1)):03d}"
    return raw.lower()


def _next_fact_id(facts: list[dict]) -> str:
    """基于现有 ``fact_NNN`` 的最大编号生成下一个 id：``max + 1``。

    性质：新增 id 一定不与现存条目重复（模块内唯一的硬约束）。
    限制：只看现存条目，不保存「曾经用过的最大编号」，因此删除最大编号后
    那个编号会被下一次新增复用（例如只剩 fact_001 时新增得到 fact_002）。
    ``memory.json`` 是纯数组格式，额外计数器需要单独的旁路状态文件，
    与数组本体容易不同步，故不引入。
    """
    max_number = 0
    for item in facts:
        match = _FACT_ID_PATTERN.match(str(item.get("id") or "").lower())
        if match:
            max_number = max(max_number, int(match.group(1)))
    return f"fact_{max_number + 1:03d}"


# ---------------------------------------------------------------------------
# 对外接口
# ---------------------------------------------------------------------------
def list_facts() -> list[dict]:
    """读取全部事实条目；文件缺失或损坏时返回空列表。"""
    facts = _normalize(read_json(facts_path(), []))
    logger.info("读取事实记忆：%d 条", len(facts))
    return facts


def add_fact(text: str) -> dict:
    """新增一条事实并持久化，返回新条目 ``{id, text, created_at}``。

    参数：text 为事实正文；空正文抛 :class:`ValueError`（调用方转可读提示）。
    """
    content = str(text or "").strip()
    if not content:
        raise ValueError("事实内容不能为空")

    facts = list_facts()
    entry = {
        "id": _next_fact_id(facts),
        "text": content,
        "created_at": now_iso(),
    }
    facts.append(entry)
    write_json_atomic(facts_path(), facts)
    logger.info("新增事实：id=%s 共 %d 条", entry["id"], len(facts))
    return entry


def update_fact(fact_id: str, text: str) -> bool:
    """就地改写指定 id 的事实正文，返回是否命中。

    保留原有 ``id`` 与 ``created_at``，只替换 ``text`` 并写入 ``updated_at``；
    ``fact_id`` 不存在时返回 ``False``（不新增条目，调用方自行决定是否降级
    为 :func:`add_fact`）。``fact_id`` 支持 ``fact_001`` / ``001`` / ``1``；
    空正文抛 :class:`ValueError`（与 :func:`add_fact` 一致）。
    """
    target = _normalize_id(fact_id)
    if not target:
        return False
    content = str(text or "").strip()
    if not content:
        raise ValueError("事实内容不能为空")

    facts = list_facts()
    for item in facts:
        if str(item.get("id") or "").lower() != target:
            continue
        item["text"] = content
        item["updated_at"] = now_iso()
        write_json_atomic(facts_path(), facts)
        logger.info("更新事实：id=%s", target)
        return True

    logger.info("更新事实未命中：id=%s", target)
    return False


def forget_fact(fact_id: str) -> bool:
    """删除指定 id 的事实，返回是否真的删除了条目。

    参数：fact_id 支持 ``fact_001`` / ``001`` / ``1``（见 :func:`_normalize_id`）。
    """
    target = _normalize_id(fact_id)
    if not target:
        return False

    facts = list_facts()
    remaining = [
        item for item in facts if str(item.get("id") or "").lower() != target
    ]
    if len(remaining) == len(facts):
        logger.info("删除事实未命中：id=%s", target)
        return False

    write_json_atomic(facts_path(), remaining)
    logger.info("删除事实：id=%s 剩余 %d 条", target, len(remaining))
    return True


def prompt_block(
    facts: list[dict] | None = None,
    *,
    limit: int = PROMPT_FACT_LIMIT,
    text_limit: int = PROMPT_TEXT_LIMIT,
) -> str:
    """组装系统提示用的 ``[长期记忆]`` 段落；没有事实时返回空串。

    参数：
        facts 为事实条目数组，``None`` 表示现读 ``memory.json``；
        limit 为最多注入的条数（取最近的 N 条）；
        text_limit 为单条正文的最大字符数，超出部分以省略号收尾。

    返回：多行文本；无事实时返回 ``""``（调用方据此不注入）。
    """
    items = list_facts() if facts is None else _normalize(facts)
    if not items:
        return ""

    max_items = max(1, int(limit))
    max_chars = max(1, int(text_limit))
    selected = items[-max_items:]

    lines = [f"{PROMPT_HEADER}以下事实由用户长期积累，仅在相关时参考，不要主动复述："]
    for item in selected:
        text = item["text"]
        if len(text) > max_chars:
            text = text[:max_chars] + "…"
        lines.append(f"- {item['id']} {text}")
    return "\n".join(lines)
