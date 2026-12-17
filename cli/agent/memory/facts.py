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

import importlib
import logging
import math
import re
import sqlite3
import struct
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .paths import data_dir, now_iso, read_json, write_json_atomic

logger = logging.getLogger(__name__)

# 事实文件固定名（与 preferences.json / todos.json / history.json 同级）。
FACTS_FILENAME = "memory.json"

# 事实 id 形态：``fact_001``；实体 id 形态：``ent_001``。
_FACT_ID_PATTERN = re.compile(r"^fact_(\d+)$")
_ENTITY_ID_PATTERN = re.compile(r"^ent_(\d+)$")

# M11：实体类型白名单。
ENTITY_TYPES = ("person", "place", "project")

# M12：可选语义向量检索（fastembed 未安装时退回关键词排序）。
VECTORS_FILENAME = "fact_vectors.sqlite"
EMBEDDING_MODEL = "BAAI/bge-small-zh-v1.5"
HYBRID_VECTOR_WEIGHT = 0.6
HYBRID_KEYWORD_WEIGHT = 0.4

# 相关性打分用的字符/词切分：中文按连续汉字取字符 bigram，英文按字母数字词。
_CJK_RUN_PATTERN = re.compile(r"[一-鿿]+")
_WORD_PATTERN = re.compile(r"[a-z0-9]+")

# 系统提示注入上限：只取最近 N 条，单条正文最多 M 个字符。
PROMPT_FACT_LIMIT = 20
PROMPT_TEXT_LIMIT = 200

# 注入段落的标题（规格：``[长期记忆] …``）。
PROMPT_HEADER = "[长期记忆]"

# M13：推断事实超过该天数未使用则在注入时降权（排到已确认/近期使用的事实后面）。
STALE_INFERRED_DAYS = 90
# 降权系数：命中的旧推断事实得分乘以该系数，且排序时放到非降权条目之后。
STALE_INFERRED_PENALTY = 0.5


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

    老格式条目缺少 ``source`` / ``inferred`` / ``entity_id`` 时按原语义处理，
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
        entry = {
            "id": str(item.get("id") or ""),
            "text": text,
            "created_at": str(item.get("created_at") or ""),
            "updated_at": str(item.get("updated_at") or ""),
            "source": _normalize_source(item.get("source")),
            "inferred": _normalize_inferred(item.get("inferred")),
            "last_used_at": str(item.get("last_used_at") or ""),
        }
        entity_id = str(item.get("entity_id") or "").strip()
        if entity_id:
            entry["entity_id"] = entity_id
        facts.append(entry)
    return facts


def _normalize_entities(items: Any) -> list[dict]:
    """规整实体数组：保留 person / place / project 且 name 非空的条目。"""
    if not isinstance(items, list):
        return []
    entities: list[dict] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        entity_type = str(item.get("type") or "").strip().lower()
        name = str(item.get("name") or "").strip()
        if entity_type not in ENTITY_TYPES or not name:
            continue
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        raw_aliases = item.get("aliases")
        aliases: list[str] = []
        if isinstance(raw_aliases, list):
            for alias in raw_aliases:
                text = str(alias).strip()
                if text and text != name and text not in aliases:
                    aliases.append(text)
        entities.append(
            {
                "id": str(item.get("id") or "").strip(),
                "type": entity_type,
                "name": name,
                "aliases": aliases,
            }
        )
    return entities


def _load_store() -> tuple[list[dict], list[dict]]:
    """读取 memory.json，兼容旧数组格式与 {facts, entities} 对象格式。"""
    raw = read_json(facts_path(), None)
    if raw is None:
        return [], []
    if isinstance(raw, list):
        return _normalize(raw), []
    if isinstance(raw, dict):
        if "facts" not in raw and "entities" not in raw:
            logger.warning("事实记忆文件结构异常，按空列表处理")
            return [], []
        facts = _normalize(raw.get("facts", []))
        entities = _normalize_entities(raw.get("entities", []))
        return facts, entities
    logger.warning("事实记忆文件结构异常，按空列表处理")
    return [], []


def _save_store(facts: list[dict], entities: list[dict]) -> None:
    """写回 memory.json；无实体时保持旧数组格式，有实体时写顶层对象。"""
    if entities:
        write_json_atomic(facts_path(), {"facts": facts, "entities": entities})
    else:
        write_json_atomic(facts_path(), facts)


def _next_entity_id(entities: list[dict]) -> str:
    max_number = 0
    for item in entities:
        match = _ENTITY_ID_PATTERN.match(str(item.get("id") or "").lower())
        if match:
            max_number = max(max_number, int(match.group(1)))
    return f"ent_{max_number + 1:03d}"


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
# M11：实体读写
# ---------------------------------------------------------------------------
def list_entities() -> list[dict]:
    """读取全部实体（老数据无 entities 字段时返回空列表）。"""
    return _load_store()[1]


def upsert_entity(
    entity_type: str, name: str, aliases: list[str] | None = None
) -> dict:
    """按 name（忽略大小写）去重插入或更新实体，返回实体条目。"""
    kind = str(entity_type or "").strip().lower()
    if kind not in ENTITY_TYPES:
        raise ValueError(
            f"实体类型必须是 {' / '.join(ENTITY_TYPES)}：{entity_type!r}"
        )
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError("实体名称不能为空")
    clean_aliases: list[str] = []
    if isinstance(aliases, list):
        for alias in aliases:
            text = str(alias).strip()
            if text and text != clean_name and text not in clean_aliases:
                clean_aliases.append(text)

    facts, entities = _load_store()
    key = clean_name.lower()
    for existing in entities:
        if str(existing.get("name") or "").strip().lower() == key:
            merged = list(existing.get("aliases") or [])
            for alias in clean_aliases:
                if alias not in merged:
                    merged.append(alias)
            existing["aliases"] = merged
            existing["type"] = kind
            _save_store(facts, entities)
            return existing
    entity = {
        "id": _next_entity_id(entities),
        "type": kind,
        "name": clean_name,
        "aliases": clean_aliases,
    }
    entities.append(entity)
    _save_store(facts, entities)
    return entity


# ---------------------------------------------------------------------------
# M12：可选向量缓存（fastembed；未安装时完全跳过）
# ---------------------------------------------------------------------------
_EMBEDDER_CACHE: dict[str, Any] = {}


def vectors_path() -> Path:
    """向量缓存数据库路径：``<DATA_DIR>/fact_vectors.sqlite``。"""
    return data_dir() / VECTORS_FILENAME


def _vectors_conn() -> sqlite3.Connection:
    path = vectors_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0)
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS fact_vectors ("
        "fact_id TEXT PRIMARY KEY, vector BLOB)"
    )
    return conn


def _pack_vector(values: list[float]) -> bytes:
    return struct.pack(f"<{len(values)}f", *[float(item) for item in values])


def _unpack_vector(blob: Any) -> list[float] | None:
    if not isinstance(blob, (bytes, bytearray)) or not blob or len(blob) % 4:
        return None
    count = len(blob) // 4
    return list(struct.unpack(f"<{count}f", bytes(blob)))


def _get_embedder() -> Any | None:
    """惰性加载 fastembed 模型；未安装或加载失败返回 None。

    fastembed 是可选依赖（不写入 requirements.txt），这里用变量名动态导入，
    避免被依赖静态检查当成必装第三方包。
    """
    module_name = "fastembed"
    try:
        module = importlib.import_module(module_name)
    except Exception:  # noqa: BLE001 - 可选依赖缺失
        return None
    text_embedding_cls = getattr(module, "TextEmbedding", None)
    if not callable(text_embedding_cls):
        return None
    cached_cls = _EMBEDDER_CACHE.get("cls")
    cached_model = _EMBEDDER_CACHE.get("model")
    if cached_cls is text_embedding_cls and cached_model is not None:
        return cached_model
    try:
        model = text_embedding_cls(model_name=EMBEDDING_MODEL)
    except Exception as exc:  # noqa: BLE001 - 模型加载失败按未安装处理
        logger.warning("加载 fastembed 模型失败（已退回关键词检索）：%s", exc)
        return None
    _EMBEDDER_CACHE["cls"] = text_embedding_cls
    _EMBEDDER_CACHE["model"] = model
    return model


def _embed_texts(texts: list[str]) -> list[list[float]] | None:
    """把文本列表转成向量；fastembed 不可用或失败时返回 None。"""
    if not texts:
        return []
    embedder = _get_embedder()
    if embedder is None:
        return None
    try:
        raw_vectors = list(embedder.embed(list(texts)))
    except Exception as exc:  # noqa: BLE001
        logger.warning("计算事实向量失败（已退回关键词检索）：%s", exc)
        return None
    vectors: list[list[float]] = []
    for vector in raw_vectors:
        try:
            if hasattr(vector, "tolist"):
                vector = vector.tolist()
            vectors.append([float(value) for value in vector])
        except Exception:  # noqa: BLE001
            return None
    if len(vectors) != len(texts):
        return None
    return vectors


def _store_fact_vectors(mapping: dict[str, list[float]]) -> None:
    if not mapping:
        return
    conn = None
    try:
        conn = _vectors_conn()
        with conn:
            for fact_id, vector in mapping.items():
                conn.execute(
                    "INSERT OR REPLACE INTO fact_vectors(fact_id, vector) VALUES(?, ?)",
                    (str(fact_id), _pack_vector(vector)),
                )
    except Exception as exc:  # noqa: BLE001 - 向量缓存失败不影响事实读写
        logger.warning("写入事实向量缓存失败：%s", exc)
    finally:
        if conn is not None:
            conn.close()


def _load_fact_vectors(fact_ids: list[str]) -> dict[str, list[float]]:
    if not fact_ids:
        return {}
    path = vectors_path()
    if not path.is_file():
        return {}
    conn = None
    try:
        conn = sqlite3.connect(str(path), timeout=30.0)
        placeholders = ",".join("?" for _ in fact_ids)
        rows = conn.execute(
            f"SELECT fact_id, vector FROM fact_vectors WHERE fact_id IN ({placeholders})",
            fact_ids,
        ).fetchall()
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取事实向量缓存失败：%s", exc)
        return {}
    finally:
        if conn is not None:
            conn.close()
    vectors: dict[str, list[float]] = {}
    for fact_id, blob in rows:
        vector = _unpack_vector(blob)
        if vector is not None:
            vectors[str(fact_id)] = vector
    return vectors


def _delete_fact_vector(fact_id: str) -> None:
    path = vectors_path()
    if not path.is_file():
        return
    conn = None
    try:
        conn = sqlite3.connect(str(path), timeout=30.0)
        with conn:
            conn.execute("DELETE FROM fact_vectors WHERE fact_id = ?", (str(fact_id),))
    except Exception as exc:  # noqa: BLE001
        logger.warning("删除事实向量缓存失败：%s", exc)
    finally:
        if conn is not None:
            conn.close()


def _index_fact_vector(fact_id: str, text: str) -> None:
    """为单条事实增量计算并缓存向量；未安装 fastembed 时静默跳过。"""
    try:
        vectors = _embed_texts([str(text or "")])
    except Exception as exc:  # noqa: BLE001
        logger.warning("事实向量计算失败（已忽略）：%s", exc)
        return
    if vectors:
        _store_fact_vectors({str(fact_id): vectors[0]})


def _ensure_fact_vectors(items: list[dict]) -> dict[str, list[float]] | None:
    """加载已缓存向量，并对缺向量的旧事实懒补；fastembed 不可用返回 None。"""
    ids = [
        str(item.get("id") or "").strip()
        for item in items
        if str(item.get("id") or "").strip()
    ]
    cached = _load_fact_vectors(ids) if ids else {}
    missing = [
        (str(item.get("id") or "").strip(), str(item.get("text") or ""))
        for item in items
        if str(item.get("id") or "").strip()
        and str(item.get("id") or "").strip() not in cached
    ]
    if not missing:
        if not cached:
            # 没有任何可缓存 id 时也探测一次依赖是否可用。
            probe = _embed_texts(["probe"])
            return {} if probe is None else cached
        return cached
    texts = [text for _, text in missing]
    vectors = _embed_texts(texts)
    if vectors is None:
        return None
    fresh = {
        fact_id: vector for (fact_id, _), vector in zip(missing, vectors)
    }
    _store_fact_vectors(fresh)
    cached.update(fresh)
    return cached


def _cosine_similarity(left: list[float], right: list[float]) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    left_norm = math.sqrt(sum(a * a for a in left))
    right_norm = math.sqrt(sum(b * b for b in right))
    if left_norm == 0.0 or right_norm == 0.0:
        return 0.0
    value = dot / (left_norm * right_norm)
    return max(0.0, min(1.0, value))


# ---------------------------------------------------------------------------
# 对外接口
# ---------------------------------------------------------------------------
def list_facts() -> list[dict]:
    """读取全部事实条目；文件缺失或损坏时返回空列表。"""
    facts, _entities = _load_store()
    logger.info("读取事实记忆：%d 条", len(facts))
    return facts


def add_fact(
    text: str,
    *,
    source: str = "user",
    inferred: bool = False,
    entity_id: str | None = None,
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

    facts, entities = _load_store()
    entry = {
        "id": _next_fact_id(facts),
        "text": content,
        "created_at": now_iso(),
        "source": _normalize_source(source),
        "inferred": _normalize_inferred(inferred),
        "last_used_at": "",
    }
    clean_entity = str(entity_id or "").strip()
    if clean_entity:
        entry["entity_id"] = clean_entity
    facts.append(entry)
    _save_store(facts, entities)
    _index_fact_vector(entry["id"], content)
    logger.info("新增事实：id=%s 共 %d 条", entry["id"], len(facts))
    return entry


def update_fact(
    fact_id: str,
    text: str,
    *,
    source: str | None = None,
    inferred: bool | None = None,
    entity_id: str | None = None,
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

    facts, entities = _load_store()
    for item in facts:
        if str(item.get("id") or "").lower() != target:
            continue
        item["text"] = content
        item["updated_at"] = now_iso()
        if source is not None:
            item["source"] = _normalize_source(source, default="assistant")
        if inferred is not None:
            item["inferred"] = _normalize_inferred(inferred, default=True)
        if entity_id is not None:
            clean_entity = str(entity_id).strip()
            if clean_entity:
                item["entity_id"] = clean_entity
            else:
                item.pop("entity_id", None)
        _save_store(facts, entities)
        _index_fact_vector(target, content)
        logger.info("更新事实：id=%s", target)
        return True

    logger.info("更新事实未命中：id=%s", target)
    return False


def confirm_fact(fact_id: str) -> bool:
    """确认一条推断事实：把 ``inferred`` 置为 False 并写入 ``updated_at``。

    参数：fact_id 支持 ``fact_001`` / ``001`` / ``1``（见 :func:`_normalize_id`）。
    返回：是否命中并已确认；id 不存在时返回 False，不新增条目。
    """
    target = _normalize_id(fact_id)
    if not target:
        return False

    facts, entities = _load_store()
    for item in facts:
        if str(item.get("id") or "").lower() != target:
            continue
        item["inferred"] = False
        item["updated_at"] = now_iso()
        _save_store(facts, entities)
        logger.info("确认事实：id=%s", target)
        return True

    logger.info("确认事实未命中：id=%s", target)
    return False


def forget_fact(fact_id: str) -> bool:
    """删除指定 id 的事实，返回是否真的删除了条目。

    参数：fact_id 支持 ``fact_001`` / ``001`` / ``1``（见 :func:`_normalize_id`）。
    """
    target = _normalize_id(fact_id)
    if not target:
        return False

    facts, entities = _load_store()
    remaining = [
        item for item in facts if str(item.get("id") or "").lower() != target
    ]
    if len(remaining) == len(facts):
        logger.info("删除事实未命中：id=%s", target)
        return False

    _save_store(remaining, entities)
    _delete_fact_vector(target)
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


def _parse_timestamp(value: Any) -> datetime | None:
    """解析 ISO8601 时间字符串；带时区的转成本地 naive 时间，非法返回 None。"""
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone().replace(tzinfo=None)
    return parsed


def _is_stale_inferred(item: dict, now: datetime | None = None) -> bool:
    """M13：inferred=True 且超过 90 天未使用（或从未使用过）的事实。"""
    if not _normalize_inferred(item.get("inferred")):
        return False
    reference = (
        _parse_timestamp(item.get("last_used_at"))
        or _parse_timestamp(item.get("updated_at"))
        or _parse_timestamp(item.get("created_at"))
    )
    if reference is None:
        return False
    current = now or datetime.now()
    return current - reference > timedelta(days=STALE_INFERRED_DAYS)


def _score_items(
    items: list[dict], query: str, now: datetime | None = None
) -> tuple[list[tuple[float, int]], list[bool]]:
    """混合检索打分：返回命中的 (score, index)（按相关度降序）与过期标记。"""
    features = _text_features(query)
    fact_vectors = _ensure_fact_vectors(items)
    query_vector: list[float] | None = None
    if fact_vectors:
        query_vectors = _embed_texts([str(query)])
        if query_vectors:
            query_vector = query_vectors[0]
    current = now or datetime.now()
    stale = [_is_stale_inferred(item, current) for item in items]
    scored: list[tuple[float, int]] = []
    for index, item in enumerate(items):
        keyword_score = _relevance_score(features, item.get("text"))
        fact_id = str(item.get("id") or "").strip()
        vector = (
            fact_vectors.get(fact_id)
            if fact_vectors is not None and query_vector is not None
            else None
        )
        if vector is not None and query_vector is not None:
            semantic = _cosine_similarity(query_vector, vector)
            score = (
                semantic * HYBRID_VECTOR_WEIGHT
                + keyword_score * HYBRID_KEYWORD_WEIGHT
            )
        else:
            score = keyword_score
        if stale[index]:
            score *= STALE_INFERRED_PENALTY
        scored.append((score, index))
    matched = sorted(
        ((score, index) for score, index in scored if score > 0),
        key=lambda pair: (-pair[0], stale[pair[1]], -pair[1]),
    )
    return matched, stale


def search_facts(query: str, limit: int | None = None) -> list[dict]:
    """按 query 混合检索事实：只返回命中的条目（按相关度降序）。

    ``query`` 为空（None / 纯空白）时返回全部事实（保持原有全量语义）；
    ``limit`` 为 None 时返回全部命中条目。复用与 :func:`prompt_block`
    相同的打分（关键词 + 可选 fastembed 向量加权、过期推断事实降权）。
    """
    items = list_facts()
    text = str(query or "").strip()
    if not text:
        return items if limit is None else items[: max(1, int(limit))]
    if not items:
        return []
    matched, _stale = _score_items(items, text)
    results = [items[index] for _score, index in matched]
    if limit is not None:
        results = results[: max(1, int(limit))]
    return results


def _select_items(
    items: list[dict], max_items: int, query: str | None
) -> list[dict]:
    """按 query 选注入条目：相关性优先、同分取新，不足时用最近条目补满。

    ``query`` 为空（None / 纯空白）时保持旧行为：直接取最近 ``max_items`` 条。
    返回结果按 ``created_at`` 升序排列（后者更新），可读性更好。
    """
    now = datetime.now()
    stale = [_is_stale_inferred(item, now) for item in items]
    if not query or not str(query).strip():
        fresh = [index for index in range(len(items)) if not stale[index]]
        old = [index for index in range(len(items)) if stale[index]]
        chosen = fresh[-max_items:]
        if len(chosen) < max_items and old:
            chosen = old[-(max_items - len(chosen)):] + chosen
        chosen.sort(
            key=lambda index: (
                stale[index],
                str(items[index].get("created_at") or ""),
                index,
            )
        )
        return [items[index] for index in chosen]

    matched, stale = _score_items(items, str(query), now)
    chosen = [index for _, index in matched[:max_items]]
    if len(chosen) < max_items:
        taken = set(chosen)
        # 补满名额时优先未过期的近期条目，过期推断事实排到最后。
        for want_stale in (False, True):
            for index in range(len(items) - 1, -1, -1):
                if len(chosen) >= max_items:
                    break
                if index in taken or stale[index] != want_stale:
                    continue
                chosen.append(index)
                taken.add(index)
            if len(chosen) >= max_items:
                break
    chosen.sort(
        key=lambda index: (
            stale[index],
            str(items[index].get("created_at") or ""),
            index,
        )
    )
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
