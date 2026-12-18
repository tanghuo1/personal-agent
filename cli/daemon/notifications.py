"""通知中心持久化（H3）：读写 ``events.db`` 的 ``notifications`` 表。

表结构::

    notifications(
        id TEXT PRIMARY KEY,
        created_at REAL,
        title TEXT,
        body TEXT,
        source TEXT,
        session_id TEXT,
        schedule_id TEXT,
        read INTEGER DEFAULT 0
    )

写入后若不在免打扰时段且配置了 ``PUSH_CHANNELS``，会尽力推送到外部渠道
（见 :mod:`daemon.pushers`）；推送失败不影响入库。
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .pushers import dispatch_push, in_quiet_hours
from .schedule import default_db_path

logger = logging.getLogger(__name__)

_SCHEMA_LOCK = threading.RLock()
_INITIALIZED: set[str] = set()


@contextmanager
def _connection(db_path: Path | None = None):
    path = Path(db_path) if db_path is not None else default_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path), timeout=30.0)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA busy_timeout = 30000")
        with connection:
            yield connection
    finally:
        connection.close()


def _ensure_schema(db_path: Path | None = None) -> None:
    path = Path(db_path) if db_path is not None else default_db_path()
    key = str(path.resolve())
    with _SCHEMA_LOCK:
        if key in _INITIALIZED and path.exists():
            return
        with _connection(path) as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS notifications (
                    id TEXT PRIMARY KEY,
                    created_at REAL,
                    title TEXT,
                    body TEXT,
                    source TEXT,
                    session_id TEXT,
                    schedule_id TEXT,
                    read INTEGER DEFAULT 0,
                    action_label TEXT DEFAULT '',
                    action_ref TEXT,
                    silent INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS notifications_unread_idx
                    ON notifications(read, created_at);
                """
            )
            # 旧库迁移：早期 notifications 表没有 schedule_id 列，缺失时补上。
            columns = {
                str(row["name"])
                for row in connection.execute(
                    "PRAGMA table_info(notifications)"
                ).fetchall()
            }
            if "schedule_id" not in columns:
                connection.execute(
                    "ALTER TABLE notifications ADD COLUMN schedule_id TEXT"
                )
            # F12：通知上的可执行操作（如延迟发信的「撤回」按钮）。
            if "action_label" not in columns:
                connection.execute(
                    "ALTER TABLE notifications ADD COLUMN action_label TEXT DEFAULT ''"
                )
            if "action_ref" not in columns:
                connection.execute(
                    "ALTER TABLE notifications ADD COLUMN action_ref TEXT"
                )
            # F2：静默通知（如早报「今日无事」）只入通知中心，不弹系统通知。
            if "silent" not in columns:
                connection.execute(
                    "ALTER TABLE notifications "
                    "ADD COLUMN silent INTEGER NOT NULL DEFAULT 0"
                )
        _INITIALIZED.add(key)


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "id": str(row["id"]),
        "created_at": float(row["created_at"] or 0.0),
        "title": str(row["title"] or ""),
        "body": str(row["body"] or ""),
        "source": str(row["source"] or ""),
        "session_id": (
            str(row["session_id"]) if row["session_id"] is not None else None
        ),
        "schedule_id": (
            str(row["schedule_id"]) if row["schedule_id"] is not None else None
        ),
        "action_label": str(row["action_label"] or ""),
        "action_ref": (
            str(row["action_ref"]) if row["action_ref"] is not None else None
        ),
        "silent": bool(row["silent"]),
        "read": bool(row["read"]),
    }


def add_notification(
    title: str,
    body: str,
    source: str,
    session_id: str | None = None,
    *,
    schedule_id: str | None = None,
    action_label: str = "",
    action_ref: str | None = None,
    silent: bool = False,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """写入一条通知并触发外部推送（免打扰/未配置渠道/静默时不推送）。

    ``db_path`` 省略时写入默认 ``DATA_DIR/daemon/events.db``；daemon 启动
    恢复等场景显式传入 store 的库路径，保证与 DaemonConfig.data_dir 一致。
    """
    path = Path(db_path) if db_path is not None else default_db_path()
    _ensure_schema(path)
    notification_id = uuid.uuid4().hex
    created_at = time.time()
    title_text = str(title or "")
    body_text = str(body or "")
    source_text = str(source or "")
    session_text = (
        str(session_id).strip()
        if isinstance(session_id, str) and session_id.strip()
        else None
    )
    schedule_text = (
        str(schedule_id).strip()
        if isinstance(schedule_id, str) and schedule_id.strip()
        else None
    )
    action_label_text = str(action_label or "").strip()
    action_ref_text = (
        str(action_ref).strip()
        if isinstance(action_ref, str) and action_ref.strip()
        else None
    )
    silent_flag = bool(silent)
    with _SCHEMA_LOCK, _connection(path) as connection:
        connection.execute(
            """
            INSERT INTO notifications(
                id, created_at, title, body, source, session_id,
                schedule_id, read, action_label, action_ref, silent
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
            """,
            (
                notification_id,
                created_at,
                title_text,
                body_text,
                source_text,
                session_text,
                schedule_text,
                action_label_text,
                action_ref_text,
                1 if silent_flag else 0,
            ),
        )
    if not silent_flag:
        try:
            dispatch_push(title_text, body_text, source=source_text)
        except Exception as exc:  # noqa: BLE001 - 推送失败不能影响通知入库
            logger.warning("通知外部推送失败：%s", exc)
    return {
        "id": notification_id,
        "created_at": created_at,
        "title": title_text,
        "body": body_text,
        "source": source_text,
        "session_id": session_text,
        "schedule_id": schedule_text,
        "action_label": action_label_text,
        "action_ref": action_ref_text,
        "silent": silent_flag,
        "read": False,
    }


def list_notifications(
    limit: int = 50,
    unread_only: bool = False,
) -> list[dict[str, Any]]:
    """按创建时间倒序列出通知；``unread_only=True`` 只返回未读。"""
    db_path = default_db_path()
    _ensure_schema(db_path)
    try:
        bound = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        bound = 50
    query = "SELECT * FROM notifications"
    params: list[Any] = []
    if unread_only:
        query += " WHERE read = 0"
    query += " ORDER BY created_at DESC, id DESC LIMIT ?"
    params.append(bound)
    with _SCHEMA_LOCK, _connection(db_path) as connection:
        rows = connection.execute(query, params).fetchall()
    return [item for item in (_row(row) for row in rows) if item is not None]


def mark_read(notification_id: str) -> bool:
    """把指定通知标记为已读；id 不存在时返回 False。"""
    db_path = default_db_path()
    _ensure_schema(db_path)
    with _SCHEMA_LOCK, _connection(db_path) as connection:
        cursor = connection.execute(
            "UPDATE notifications SET read = 1 WHERE id = ?",
            (str(notification_id),),
        )
        return int(cursor.rowcount or 0) > 0


def mark_all_read() -> int:
    """把全部未读通知标记为已读，返回被更新的行数。"""
    db_path = default_db_path()
    _ensure_schema(db_path)
    with _SCHEMA_LOCK, _connection(db_path) as connection:
        cursor = connection.execute(
            "UPDATE notifications SET read = 1 WHERE read = 0"
        )
        return int(cursor.rowcount or 0)


def clear_notification_action(
    notification_id: str, *, db_path: Path | None = None
) -> bool:
    """清除通知上的操作按钮（例如邮件已撤回/已发出后）。"""
    if not isinstance(notification_id, str) or not notification_id.strip():
        return False
    db_path = Path(db_path) if db_path is not None else default_db_path()
    _ensure_schema(db_path)
    with _SCHEMA_LOCK, _connection(db_path) as connection:
        cursor = connection.execute(
            "UPDATE notifications SET action_label = '', action_ref = NULL "
            "WHERE id = ?",
            (str(notification_id),),
        )
        return int(cursor.rowcount or 0) > 0


def latest_schedule_results() -> dict[str, dict[str, Any]]:
    """每个定时任务最近一条结果通知（``source='schedule'`` 且带 schedule_id）。"""
    db_path = default_db_path()
    _ensure_schema(db_path)
    with _SCHEMA_LOCK, _connection(db_path) as connection:
        rows = connection.execute(
            """
            SELECT * FROM (
                SELECT *, ROW_NUMBER() OVER (
                    PARTITION BY schedule_id
                    ORDER BY created_at DESC, id DESC
                ) AS rn
                FROM notifications
                WHERE source = 'schedule' AND schedule_id IS NOT NULL
            )
            WHERE rn = 1
            """
        ).fetchall()
    result: dict[str, dict[str, Any]] = {}
    for row in rows:
        item = _row(row)
        if item is not None and item["schedule_id"]:
            result[str(item["schedule_id"])] = item
    return result


def unread_count() -> int:
    """返回未读通知数量。"""
    db_path = default_db_path()
    _ensure_schema(db_path)
    with _SCHEMA_LOCK, _connection(db_path) as connection:
        row = connection.execute(
            "SELECT COUNT(*) AS count FROM notifications WHERE read = 0"
        ).fetchone()
    return int(row["count"]) if row is not None else 0


__all__ = [
    "add_notification",
    "clear_notification_action",
    "in_quiet_hours",
    "latest_schedule_results",
    "list_notifications",
    "mark_all_read",
    "mark_read",
    "unread_count",
]
