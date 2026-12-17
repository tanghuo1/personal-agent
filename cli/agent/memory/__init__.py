"""记忆层包（规格 3.2.3）。

按偏好 / 待办 / 历史拆分为独立模块，``__init__`` 重新导出原单文件版
全部函数名，保证 ``from agent.memory import load_preferences`` 等旧用法不断。
"""

from __future__ import annotations

from .facts import (
    add_fact,
    confirm_fact,
    facts_path,
    forget_fact,
    list_entities,
    list_facts,
    prompt_block as facts_prompt_block,
    search_facts,
    upsert_entity,
    vectors_path,
)
from .compaction import CompactionResult, compact_history
from .extract import (
    extract_facts,
    is_duplicate,
    maybe_extract_facts,
    normalize_fact_text,
)
from .history import (
    append_history,
    count_history,
    load_history,
    read_history,
    write_history,
)
from .paths import (
    data_dir,
    history_path,
    log_path,
    preferences_path,
    todos_path,
)
from .preferences import DEFAULT_PREFERENCES, load_preferences, save_preferences
from .sessions import (
    list_sessions,
    load_session,
    restore_session,
    save_session,
    session_path,
    sessions_dir,
)
from .todos import add_todo, load_todos, save_todos

__all__ = [
    "DEFAULT_PREFERENCES",
    # 事实记忆
    "add_fact",
    "confirm_fact",
    "list_facts",
    "forget_fact",
    "search_facts",
    "facts_path",
    "facts_prompt_block",
    "list_entities",
    "upsert_entity",
    "vectors_path",
    # 自动事实提炼
    "maybe_extract_facts",
    "extract_facts",
    "is_duplicate",
    "normalize_fact_text",
    # 会话快照
    "save_session",
    "load_session",
    "list_sessions",
    "restore_session",
    "session_path",
    "sessions_dir",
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
    "read_history",
    "write_history",
    "count_history",
    # 上下文压缩
    "compact_history",
    "CompactionResult",
    # 路径
    "data_dir",
    "preferences_path",
    "todos_path",
    "history_path",
    "log_path",
]