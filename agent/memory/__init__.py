"""记忆层包（规格 3.2.3）。

按偏好 / 待办 / 历史拆分为独立模块，``__init__`` 重新导出原单文件版
全部函数名，保证 ``from agent.memory import load_preferences`` 等旧用法不断。
"""

from __future__ import annotations

from .history import append_history, load_history
from .paths import (
    data_dir,
    history_path,
    log_path,
    preferences_path,
    todos_path,
)
from .preferences import DEFAULT_PREFERENCES, load_preferences, save_preferences
from .todos import add_todo, load_todos, save_todos

__all__ = [
    "DEFAULT_PREFERENCES",
    # 偏好
    "load_preferences",
    "save_preferences",
    # 待办
    "load_todos",
    "save_todos",
    "add_todo",
    # 历史
    "load_history",
    "append_history",
    # 路径
    "data_dir",
    "preferences_path",
    "todos_path",
    "history_path",
    "log_path",
]