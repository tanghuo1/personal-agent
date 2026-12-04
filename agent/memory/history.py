"""对话历史读写（规格 3.2.3 / CLI v2 P2-4）。"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from .paths import history_path, now_iso, read_json, write_json_atomic

logger = logging.getLogger(__name__)

# 历史文件条数上限（CLI v2 P2-4）：超限时裁剪最旧记录。
# 配置项 HISTORY_MAX_ENTRIES；<= 0 表示不限制（保留旧行为）。
DEFAULT_HISTORY_MAX_ENTRIES = 500


def _max_entries() -> int:
    """读取历史条数上限。

    优先用环境变量 ``HISTORY_MAX_ENTRIES``；未设置时用默认值 500。
    非法取值回退到默认值，<= 0 表示不限制。
    """
    raw = os.getenv("HISTORY_MAX_ENTRIES", "").strip()
    if not raw:
        return DEFAULT_HISTORY_MAX_ENTRIES
    try:
        value = int(raw)
    except ValueError:
        logger.warning("HISTORY_MAX_ENTRIES 取值非法：%r，回退 %d", raw, DEFAULT_HISTORY_MAX_ENTRIES)
        return DEFAULT_HISTORY_MAX_ENTRIES
    return value


def _load_all_history(path: Path | None = None) -> list[dict]:
    """读取完整历史（内部使用）；``path`` 为空时读全局历史文件。"""
    raw = read_json(path or history_path(), [])
    if not isinstance(raw, list):
        logger.warning("历史文件结构异常，按空列表处理")
        return []
    return [item for item in raw if isinstance(item, dict)]


def load_history(limit: int, path: Path | None = None) -> list[dict]:
    """返回最近 ``limit`` 条对话历史；``limit <= 0`` 返回空列表。

    语义与旧版一致：只按条数截断，不受文件上限影响。
    ``path`` 非空时读写该文件（daemon 的每会话历史）；为空时沿用全局路径。
    """
    if not isinstance(limit, int) or limit <= 0:
        return []
    entries = _load_all_history(path)[-limit:]
    logger.info("读取历史：最近 %d 条（limit=%d）", len(entries), limit)
    return entries


def append_history(entry: dict, *, path: Path | None = None) -> None:
    """追加一条对话历史并持久化；缺省 ``timestamp`` 时自动补当前时间。

    追加后按 ``HISTORY_MAX_ENTRIES`` 裁剪最旧记录（CLI v2 P2-4），
    发生裁剪时记录 INFO 日志。``path`` 非空时写该文件（daemon 的每会话历史）。
    """
    if not isinstance(entry, dict) or "role" not in entry or "content" not in entry:
        logger.warning("历史条目缺少 role/content，已忽略")
        return
    record = dict(entry)
    record.setdefault("timestamp", now_iso())
    history = _load_all_history(path)
    history.append(record)

    limit = _max_entries()
    if limit > 0 and len(history) > limit:
        removed = len(history) - limit
        history = history[-limit:]
        logger.info("历史条数超过上限 %d，已裁剪最旧的 %d 条", limit, removed)

    write_json_atomic(path or history_path(), history)
    logger.info("追加历史：role=%s 共 %d 条", record.get("role"), len(history))
