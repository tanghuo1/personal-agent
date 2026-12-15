"""事实记忆读写（v4 阶段 I-D / MASTER-PLAN P0 #6）。

数据文件：``DATA_DIR/memory.json``，结构为条目数组，每条：

    {"id": "fact_001", "text": "正文", "created_at": "2026-12-01T10:00:00",
     "source": "user", "inferred": false}

被 :func:`update_fact` 改写过的条目会额外带 ``updated_at``（id 与 created_at
保持不变）。``source``（user / assistant）与 ``inferred``（bool）用于区分
用户直接陈述与模型推断；老数据缺少这两个字段时读取按 user / False 处理，
不迁移文件。``inferred=True`` 的事实注入上下文时会标注「（推断，未确认）」。
约定：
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

# 相关性打分用的字符/词切分：中文按连续汉字取字符 bigram，英文按字母数字词。
_CJK_RUN_PATTERN = re.compile(r"[一-鿿]+")
_WORD_PATTERN = re.compile(r"[a-z0-9]+")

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


def _normalize_source(value: Any, default: str = "user") -> str:
    """把来源规整为 ``user`` / ``assistant``；缺失或非法时回退默认值。"""
    if isinstance(value, str):
        raw = value.strip().lower()
        if raw in ("user", "assistant"):
            return raw
    return default


def _normalize_inferred(value: Any, default: bool = False) -> bool:
    """把 ``inferred`` 规整为 bool；缺失时按默认值（老数据为 False）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        raw = value.strip().lower()
        if raw in ("true", "1", "yes"):
            return True
        if raw in ("false", "0", "no"):
            return False
    return default


def _normalize(items: Any) -> list[dict]:
    """把原始 JSON 规整为事实条目数组：丢弃非 dict 与空正文条目。

    老格式条目缺少 ``source`` / ``inferred`` 时按 ``user`` / ``False`` 处理，
    保持既有行为；读取本身不写回文件（不迁移）。
    """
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
                "source": _normalize_source(item.get("source")),
                "inferred": _normalize_inferred(item.get("inferred")),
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


def add_fact(
    text: str,
    *,
    source: str = "user",
    inferred: bool = False,
) -> dict:
    """新增一条事实并持久化，返回新条目。

    参数：
        text 为事实正文；空正文抛 :class:`ValueError`（调用方转可读提示）；
        source 为来源（``user`` / ``assistant``，默认 ``user``）；
        inferred 为是否推断（默认 ``False``）。
    """
    content = str(text or "").strip()
    if not content:
        raise ValueError("事实内容不能为空")

    facts = list_facts()
    entry = {
        "id": _next_fact_id(facts),
        "text": content,
        "created_at": now_iso(),
        "source": _normalize_source(source),
        "inferred": _normalize_inferred(inferred),
    }
    facts.append(entry)
    write_json_atomic(facts_path(), facts)
    logger.info("新增事实：id=%s 共 %d 条", entry["id"], len(facts))
    return entry


def update_fact(
    fact_id: str,
    text: str,
    *,
    source: str | None = None,
    inferred: bool | None = None,
) -> bool:
    """就地改写指定 id 的事实正文，返回是否命中。

    保留原有 ``id`` 与 ``created_at``，只替换 ``text`` 并写入 ``updated_at``；
    给出 ``source`` / ``inferred`` 时一并更新，未给出则保留原值。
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
        if source is not None:
            item["source"] = _normalize_source(source, default="assistant")
        if inferred is not None:
            item["inferred"] = _normalize_inferred(inferred, default=True)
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


def _text_features(text: Any) -> tuple[set[str], set[str]]:
    """把文本切成 (中文特征, 英文词) 两个集合。

    中文特征包含每个汉字（兼容单字 query）与相邻汉字组成的 bigram；
    英文按小写字母数字词切分。纯本地计算，不依赖分词库。
    """
    raw = str(text or "")
    cjk: set[str] = set()
    for run in _CJK_RUN_PATTERN.findall(raw):
        for index, char in enumerate(run):
            cjk.add(char)
            if index + 1 < len(run):
                cjk.add(run[index : index + 2])
    return cjk, set(_WORD_PATTERN.findall(raw.lower()))


def _relevance_score(query_features: tuple[set[str], set[str]], text: Any) -> float:
    """计算 query 与单条事实的相关性（0~1，越接近 1 越相关）。

    中文分 = 命中 bigram 数 / query bigram 数；英文分 = 命中词数 / query 词数；
    两者相加后截断到 0~1。
    """
    query_cjk, query_words = query_features
    fact_cjk, fact_words = _text_features(text)
    score = 0.0
    if query_cjk:
        score += len(query_cjk & fact_cjk) / len(query_cjk)
    if query_words:
        score += len(query_words & fact_words) / len(query_words)
    return min(1.0, score)


def _select_items(
    items: list[dict], max_items: int, query: str | None
) -> list[dict]:
    """按 query 选注入条目：相关性优先、同分取新，不足时用最近条目补满。

    ``query`` 为空（None / 纯空白）时保持旧行为：直接取最近 ``max_items`` 条。
    返回结果按 ``created_at`` 升序排列（后者更新），可读性更好。
    """
    if not query or not str(query).strip():
        return items[-max_items:]

    features = _text_features(query)
    scored = [
        (_relevance_score(features, item.get("text")), index)
        for index, item in enumerate(items)
    ]
    matched = sorted(
        ((score, index) for score, index in scored if score > 0),
        key=lambda pair: (-pair[0], -pair[1]),
    )
    chosen = [index for _, index in matched[:max_items]]
    if len(chosen) < max_items:
        taken = set(chosen)
        for index in range(len(items) - 1, -1, -1):
            if index in taken:
                continue
            chosen.append(index)
            taken.add(index)
            if len(chosen) >= max_items:
                break
    chosen.sort(key=lambda index: (str(items[index].get("created_at") or ""), index))
    return [items[index] for index in chosen]


def prompt_block(
    facts: list[dict] | None = None,
    *,
    limit: int = PROMPT_FACT_LIMIT,
    text_limit: int = PROMPT_TEXT_LIMIT,
    query: str | None = None,
) -> str:
    """组装系统提示用的 ``[长期记忆]`` 段落；没有事实时返回空串。

    参数：
        facts 为事实条目数组，``None`` 表示现读 ``memory.json``；
        limit 为最多注入的条数；
        text_limit 为单条正文的最大字符数，超出部分以省略号收尾；
        query 为当前用户消息。给出时按「相关性 + 新近度」混合选条目
        （纯本地打分，见 :func:`_select_items`）；省略时取最近的 N 条。

    返回：多行文本；无事实时返回 ``""``（调用方据此不注入）。
    """
    items = list_facts() if facts is None else _normalize(facts)
    if not items:
        return ""

    max_items = max(1, int(limit))
    max_chars = max(1, int(text_limit))
    selected = _select_items(items, max_items, query)

    lines = [f"{PROMPT_HEADER}以下事实由用户长期积累，仅在相关时参考，不要主动复述："]
    for item in selected:
        text = item["text"]
        if len(text) > max_chars:
            text = text[:max_chars] + "…"
        marker = "（推断，未确认）" if item.get("inferred") else ""
        lines.append(f"- {item['id']} {marker}{text}")
    return "\n".join(lines)
