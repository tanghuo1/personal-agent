"""会话快照保存与恢复（v4 阶段 I-D / MASTER-PLAN P0 #7）。

快照目录：``DATA_DIR/sessions/<tag>.json``，结构：

    {
      "tag": "work",
      "saved_at": "2026-12-01T10:00:00",
      "model": "网关模型 id",
      "history": [{"role": "user", "content": "..."}, ...],
      "todos": [{"id": "todo_001", "text": "...", "status": "pending"}, ...]
    }

约定：
- 标签只允许 ``[A-Za-z0-9_-]{1,32}``，非法标签直接拒绝（``ValueError``），
  避免路径穿越与非法文件名；
- 快照不包含任何 API Key、网关地址等鉴权信息；
- 恢复时先备份现有 ``history.json`` / ``todos.json`` 为 ``*.bak``，
  再原子写回；模型只写回当前会话（:func:`agent.provider.set_active_model`），
  不写任何配置文件。
"""

from __future__ import annotations

import logging
import re
import shutil
from pathlib import Path
from typing import Any, Callable

from .history import load_history, write_history
from .paths import (
    data_dir,
    history_path,
    now_iso,
    read_json,
    todos_path,
    write_json_atomic,
)
from .todos import load_todos

logger = logging.getLogger(__name__)

# 快照目录名（位于 DATA_DIR 下）。
SESSIONS_DIRNAME = "sessions"

# 标签白名单：字母、数字、下划线、短横线，长度 1-32。
TAG_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
TAG_RULE_TEXT = "标签只能使用字母、数字、下划线、短横线，长度 1-32"

# 覆盖前的自动备份后缀。
BACKUP_SUFFIX = ".bak"

# 计数字段读取历史时的上限（与 CLI 统计口径一致：足够大即视为全量）。
_ALL_HISTORY = 10**6


# ---------------------------------------------------------------------------
# 路径与标签校验
# ---------------------------------------------------------------------------
def sessions_dir() -> Path:
    """快照目录：``<DATA_DIR>/sessions``。"""
    return data_dir() / SESSIONS_DIRNAME


def validate_tag(tag: Any) -> str:
    """校验快照标签，返回规范化后的标签。

    参数：tag 为用户输入标签。
    返回：去掉首尾空白后的标签。
    异常：标签非法时抛 ``ValueError``（消息可直接展示给用户）。
    """
    raw = str(tag or "").strip()
    if not TAG_PATTERN.match(raw):
        raise ValueError(f"快照{TAG_RULE_TEXT}：{raw or '(空)'}")
    return raw


def session_path(tag: Any) -> Path:
    """返回标签对应的快照文件路径（非法标签抛 ``ValueError``）。"""
    return sessions_dir() / f"{validate_tag(tag)}.json"


# ---------------------------------------------------------------------------
# 读取当前状态
# ---------------------------------------------------------------------------
def _current_history() -> list[dict]:
    """当前完整对话历史（不受 HISTORY_LIMIT 截断，快照要能整体还原）。"""
    entries = load_history(_ALL_HISTORY)
    return [dict(item) for item in entries if isinstance(item, dict)]


def _current_model() -> str:
    """当前模型：会话模型（active_model）→ 解析值；都拿不到时返回空串。"""
    try:
        from .. import provider
    except Exception as exc:  # noqa: BLE001 - 网关模块缺失按“无模型”处理
        logger.warning("读取模型失败（provider 不可用）：%s", exc)
        return ""
    try:
        active = provider.get_active_model()
    except Exception as exc:  # noqa: BLE001 - 读取会话模型失败不阻断保存
        logger.warning("读取会话模型失败：%s", exc)
        active = None
    if active:
        return str(active).strip()
    try:
        return str(provider.resolve_model() or "").strip()
    except Exception as exc:  # noqa: BLE001 - 未配置模型时允许空模型快照
        logger.info("解析模型失败，快照不记录模型：%s", exc)
        return ""


# ---------------------------------------------------------------------------
# 保存 / 读取
# ---------------------------------------------------------------------------
def save_session(
    tag: Any,
    *,
    history: list[dict] | None = None,
    model: str | None = None,
) -> dict:
    """保存当前会话快照（历史 + 待办 + 当前模型）到 ``sessions/<tag>.json``。

    参数：tag 为快照标签（非法时抛 ``ValueError``）；``history`` / ``model``
    可由调用方显式传入（R11 桌面端按当前会话快照），缺省沿用全局历史与模型。
    返回：摘要 ``{tag, path, saved_at, model, history_count, todos_count}``。
    """
    checked = validate_tag(tag)
    path = sessions_dir() / f"{checked}.json"

    if history is None:
        history = _current_history()
    else:
        history = [dict(item) for item in history if isinstance(item, dict)]
    todos = [dict(item) for item in load_todos() if isinstance(item, dict)]
    if model is None:
        model = _current_model()
    else:
        model = str(model or "").strip()
    saved_at = now_iso()

    payload = {
        "tag": checked,
        "saved_at": saved_at,
        "model": model,
        "history": history,
        "todos": todos,
    }
    write_json_atomic(path, payload)
    logger.info(
        "保存会话快照：tag=%s 历史 %d 条，待办 %d 条，模型=%s",
        checked,
        len(history),
        len(todos),
        model or "(未设置)",
    )
    return {
        "tag": checked,
        "path": str(path),
        "saved_at": saved_at,
        "model": model,
        "history_count": len(history),
        "todos_count": len(todos),
    }


def load_session(tag: Any) -> dict:
    """读取快照内容并规整字段。

    参数：tag 为快照标签（非法时抛 ``ValueError``）。
    返回：``{tag, path, saved_at, model, history, todos}``。
    异常：快照不存在抛 ``FileNotFoundError``，内容损坏抛 ``ValueError``。
    """
    path = session_path(tag)
    if not path.exists():
        raise FileNotFoundError(f"快照不存在：{path}")

    raw = read_json(path, None)
    if not isinstance(raw, dict):
        raise ValueError(f"快照文件损坏或结构异常：{path}")

    history = raw.get("history")
    todos = raw.get("todos")
    if not isinstance(history, list) or not isinstance(todos, list):
        raise ValueError(f"快照文件缺少 history/todos 数组：{path}")

    return {
        "tag": path.stem,
        "path": str(path),
        "saved_at": str(raw.get("saved_at") or ""),
        "model": str(raw.get("model") or "").strip(),
        "history": [dict(item) for item in history if isinstance(item, dict)],
        "todos": [dict(item) for item in todos if isinstance(item, dict)],
    }


def list_sessions() -> list[dict]:
    """列出全部快照摘要，按保存时间倒序（最新在前）。

    返回的每项：``{tag, path, saved_at, model, history_count, todos_count, valid}``；
    损坏的快照也会列出（``valid=False``、计数为 0），便于用户自行清理。
    """
    directory = sessions_dir()
    try:
        files = sorted(directory.glob("*.json"))
    except OSError as exc:  # noqa: BLE001 - 目录不可读时按空列表处理
        logger.warning("读取快照目录失败：%s", exc)
        return []

    items: list[dict] = []
    for path in files:
        tag = path.stem
        if not TAG_PATTERN.match(tag):
            continue
        raw = read_json(path, None)
        valid = isinstance(raw, dict)
        history = raw.get("history") if valid else None
        todos = raw.get("todos") if valid else None
        items.append(
            {
                "tag": tag,
                "path": str(path),
                "saved_at": str((raw or {}).get("saved_at") or "") if valid else "",
                "model": str((raw or {}).get("model") or "") if valid else "",
                "history_count": len(history) if isinstance(history, list) else 0,
                "todos_count": len(todos) if isinstance(todos, list) else 0,
                "valid": valid,
            }
        )

    items.sort(key=lambda item: (item["saved_at"], item["tag"]), reverse=True)
    return items


# ---------------------------------------------------------------------------
# 恢复
# ---------------------------------------------------------------------------
def _backup(path: Path) -> str | None:
    """把现有数据文件备份为 ``<name>.bak``；不存在或失败时返回 ``None``。"""
    try:
        if not path.exists():
            return None
        target = path.with_name(path.name + BACKUP_SUFFIX)
        shutil.copy2(path, target)
        logger.info("已备份 %s -> %s", path, target)
        return str(target)
    except OSError as exc:  # noqa: BLE001 - 备份失败不阻断恢复（只记警告）
        logger.warning("备份失败（%s）：%s", path, exc)
        return None


def restore_session(
    tag: Any,
    *,
    history_target: Path | None = None,
    apply_model: Callable[[str], Any] | None = None,
) -> dict:
    """把快照写回当前数据目录，并把模型写回当前会话。

    - 历史与 ``todos.json`` 覆盖前各自备份为 ``*.bak``；
    - 模型通过 :func:`agent.provider.set_active_model` 只写入会话，不写配置文件；
      ``apply_model`` 非空时改用它（R11 桌面端写回当前会话记录）；
    - ``history_target`` 非空时写入该历史文件（R11 桌面端按会话历史文件）；
    - 快照不存在或损坏时抛 ``FileNotFoundError`` / ``ValueError``，不写任何文件。

    返回：``{tag, path, saved_at, model, model_applied, history_count, todos_count, backups}``。
    """
    snapshot = load_session(tag)
    history = snapshot["history"]
    todos = snapshot["todos"]

    target = Path(history_target) if history_target is not None else history_path()
    backups = [
        backup
        for backup in (_backup(target), _backup(todos_path()))
        if backup
    ]

    write_history(history, path=target)
    write_json_atomic(todos_path(), todos)

    model = snapshot["model"]
    model_applied = False
    if model:
        try:
            if apply_model is not None:
                apply_model(model)
            else:
                from .. import provider

                provider.set_active_model(model)
            model_applied = True
        except Exception as exc:  # noqa: BLE001 - 模型恢复失败不影响数据恢复
            logger.warning("恢复会话模型失败：%s", exc)

    logger.info(
        "恢复会话快照：tag=%s 历史 %d 条，待办 %d 条，模型=%s",
        snapshot["tag"],
        len(history),
        len(todos),
        model or "(未设置)",
    )
    return {
        "tag": snapshot["tag"],
        "path": snapshot["path"],
        "saved_at": snapshot["saved_at"],
        "model": model,
        "model_applied": model_applied,
        "history_count": len(history),
        "todos_count": len(todos),
        "backups": backups,
    }
