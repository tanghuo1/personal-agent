"""事实向量缓存底层读写（由 :mod:`agent.memory.facts` 集中 re-export）。"""

from __future__ import annotations

import logging
import math
import sqlite3
import struct
from pathlib import Path
from typing import Any

from .paths import data_dir

logger = logging.getLogger("agent.memory.facts")

VECTORS_FILENAME = "fact_vectors.sqlite"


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
