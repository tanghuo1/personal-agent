"""对话历史读写（规格 3.2.3）。"""

from __future__ import annotations

import logging

from .paths import history_path, now_iso, read_json, write_json_atomic

logger = logging.getLogger(__name__)


def _load_all_history() -> list[dict]:
    """读取完整历史（内部使用）。"""
    raw = read_json(history_path(), [])
    if not isinstance(raw, list):
        logger.warning("历史文件结构异常，按空列表处理")
        return []
    return [item for item in raw if isinstance(item, dict)]


def load_history(limit: int) -> list[dict]:
    """返回最近 ``limit`` 条对话历史；``limit <= 0`` 返回空列表。"""
    if not isinstance(limit, int) or limit <= 0:
        return []
    entries = _load_all_history()[-limit:]
    logger.info("读取历史：最近 %d 条（limit=%d）", len(entries), limit)
    return entries


def append_history(entry: dict) -> None:
    """追加一条对话历史并持久化；缺省 ``timestamp`` 时自动补当前时间。"""
    if not isinstance(entry, dict) or "role" not in entry or "content" not in entry:
        logger.warning("历史条目缺少 role/content，已忽略")
        return
    record = dict(entry)
    record.setdefault("timestamp", now_iso())
    history = _load_all_history()
    history.append(record)
    write_json_atomic(history_path(), history)
    logger.info("追加历史：role=%s 共 %d 条", record.get("role"), len(history))