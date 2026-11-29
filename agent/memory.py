"""本地 JSON 记忆层（规格 3.1.3，阶段 1 单文件版）。

按阶段 2 的 ``agent/memory/`` 包结构分区（偏好 / 待办 / 历史），
后续拆包时可直接把对应区块移到独立模块，对外接口保持不变。

所有读写失败只记录日志并降级，不向调用方抛出未捕获异常。
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from . import config

logger = logging.getLogger(__name__)

DEFAULT_PREFERENCES: dict[str, Any] = {
    "name": "老大",
    "tone": "简洁直接，像私人助理一样回应",
    "extra": {},
}

_TODO_ID_PATTERN = re.compile(r"^todo_(\d+)$")

__all__ = [
    "DEFAULT_PREFERENCES",
    "load_preferences",
    "save_preferences",
    "load_todos",
    "save_todos",
    "add_todo",
    "load_history",
    "append_history",
]


# ---------------------------------------------------------------------------
# 路径派生（阶段 2 将迁移到 memory/paths.py）
# ---------------------------------------------------------------------------
def _preferences_path() -> Path:
    return config.get_settings().preferences_file


def _todos_path() -> Path:
    return config.get_settings().todos_file


def _history_path() -> Path:
    return config.get_settings().history_file


# ---------------------------------------------------------------------------
# 通用 JSON 读写（原子写入，失败降级）
# ---------------------------------------------------------------------------
def _read_json(path: Path, default: Any) -> Any:
    """读取 JSON；文件缺失或损坏时返回 ``default`` 的深拷贝。"""
    try:
        if not path.exists():
            return copy.deepcopy(default)
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except json.JSONDecodeError:
        logger.warning("记忆文件 JSON 损坏，按默认值处理：%s", path)
        return copy.deepcopy(default)
    except OSError as exc:
        logger.warning("读取记忆文件失败（%s），按默认值处理：%s", exc, path)
        return copy.deepcopy(default)


def _write_json_atomic(path: Path, data: Any) -> None:
    """原子写入：先写同目录临时文件，再替换目标文件。失败只记录日志。"""
    tmp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f"{path.name}.", suffix=".tmp", dir=str(path.parent)
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        return
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("写入记忆文件失败（%s）：%s", path, exc)
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _now_iso() -> str:
    """本地时间的 ISO8601 字符串（秒级精度）。"""
    return datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# 偏好（阶段 2 将迁移到 memory/preferences.py）
# ---------------------------------------------------------------------------
def load_preferences() -> dict:
    """加载偏好；文件不存在或损坏时返回默认偏好，并与默认值做浅合并。"""
    raw = _read_json(_preferences_path(), DEFAULT_PREFERENCES)
    if not isinstance(raw, dict):
        logger.warning("偏好文件结构异常，使用默认偏好")
        return copy.deepcopy(DEFAULT_PREFERENCES)
    merged = copy.deepcopy(DEFAULT_PREFERENCES)
    merged.update(raw)
    if not isinstance(merged.get("extra"), dict):
        merged["extra"] = {}
    return merged


def save_preferences(prefs: dict) -> None:
    """原子保存偏好。"""
    if not isinstance(prefs, dict):
        logger.warning("偏好必须为 dict，已忽略本次保存")
        return
    _write_json_atomic(_preferences_path(), prefs)


# ---------------------------------------------------------------------------
# 待办（阶段 2 将迁移到 memory/todos.py）
# ---------------------------------------------------------------------------
def load_todos() -> list[dict]:
    """加载待办数组；文件不存在或损坏时返回空列表。"""
    raw = _read_json(_todos_path(), [])
    if not isinstance(raw, list):
        logger.warning("待办文件结构异常，按空列表处理")
        return []
    return [item for item in raw if isinstance(item, dict)]


def save_todos(todos: list[dict]) -> None:
    """原子保存待办数组。"""
    if not isinstance(todos, list):
        logger.warning("待办必须为 list，已忽略本次保存")
        return
    _write_json_atomic(_todos_path(), list(todos))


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
        "created_at": _now_iso(),
        "status": "pending",
    }
    todos.append(entry)
    save_todos(todos)
    return entry


# ---------------------------------------------------------------------------
# 对话历史（阶段 2 将迁移到 memory/history.py）
# ---------------------------------------------------------------------------
def _load_all_history() -> list[dict]:
    """读取完整历史（内部使用）。"""
    raw = _read_json(_history_path(), [])
    if not isinstance(raw, list):
        logger.warning("历史文件结构异常，按空列表处理")
        return []
    return [item for item in raw if isinstance(item, dict)]


def load_history(limit: int) -> list[dict]:
    """返回最近 ``limit`` 条对话历史；``limit <= 0`` 返回空列表。"""
    if not isinstance(limit, int) or limit <= 0:
        return []
    return _load_all_history()[-limit:]


def append_history(entry: dict) -> None:
    """追加一条对话历史并持久化；缺省 ``timestamp`` 时自动补当前时间。"""
    if not isinstance(entry, dict) or "role" not in entry or "content" not in entry:
        logger.warning("历史条目缺少 role/content，已忽略")
        return
    record = dict(entry)
    record.setdefault("timestamp", _now_iso())
    history = _load_all_history()
    history.append(record)
    _write_json_atomic(_history_path(), history)