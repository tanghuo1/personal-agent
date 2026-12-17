"""一次性对话的显式上下文（桌面 daemon 并发隔离的基础）。

CLI 依赖三处进程级全局状态：``provider._active_model``、``HISTORY_FILE``
环境变量、``graph._TOOL_OBSERVER``。桌面 daemon 要给多个会话并发跑不同模型、
写不同历史、挂不同事件观察者，因此把这些值显式化。

约定：``TurnContext`` 的字段为 ``None`` 时**完全回退**到旧的全局行为，
CLI 不传 context，逐字保持现状。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Final

DEFAULT_SESSION_ID: Final = "default"


@dataclass(frozen=True, slots=True)
class TurnContext:
    """单轮对话的隔离上下文。

    - ``session_id``：会话标识，仅用于日志与事件归属。
    - ``model``：本轮模型 id；``None`` 表示沿用 ``provider.resolve_model()``。
    - ``history_file``：本轮历史文件；``None`` 表示沿用全局路径解析。
    - ``permission_mode``：本轮权限模式；``None`` 表示读取 ``config`` 默认值。
    """

    session_id: str = DEFAULT_SESSION_ID
    model: str | None = None
    history_file: Path | None = None
    permission_mode: str | None = None
    turn_id: str | None = None
