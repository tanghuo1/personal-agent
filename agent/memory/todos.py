"""待办读写（规格 3.2.3）。"""

from __future__ import annotations

import logging
import re

from .paths import now_iso, read_json, todos_path, write_json_atomic

logger = logging.getLogger(__name__)

_TODO_ID_PATTERN = re.compile(r"^todo_(\d+)$")


def load_todos() -> list[dict]:
    """加载待办数组；文件不存在或损坏时返回空列表。"""
    raw = read_json(todos_path(), [])
    if not isinstance(raw, list):
        logger.warning("待办文件结构异常，按空列表处理")
        return []
    todos = [item for item in raw if isinstance(item, dict)]
    logger.info("读取待办：%d 条", len(todos))
    return todos


def save_todos(todos: list[dict]) -> None:
    """原子保存待办数组。"""
    if not isinstance(todos, list):
        logger.warning("待办必须为 list，已忽略本次保存")
        return
    write_json_atomic(todos_path(), list(todos))
    logger.info("保存待办：%d 条", len(todos))


def _next_todo_id(todos: list[dict]) -> str:
    """基于现有 todo_NNN 的最大编号生成下一个递增 id。"""
    max_number = 0
    for item in todos:
        match = _TODO_ID_PATTERN.match(str(item.get("id", "")))
        if match:
            max_number = max(max_number, int(match.group(1)))
    return f"todo_{max_number + 1:03d}"


def add_todo(text: str) -> dict:
    """新增一条待办并持久化，返回新条目。

    返回值结构：``{"id", "text", "created_at", "status"}``。
    """
    todos = load_todos()
    entry = {
        "id": _next_todo_id(todos),
        "text": (text or "").strip(),
        "created_at": now_iso(),
        "status": "pending",
    }
    todos.append(entry)
    save_todos(todos)
    return entry