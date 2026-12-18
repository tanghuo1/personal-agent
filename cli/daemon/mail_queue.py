"""发信撤回窗口队列（阶段 E · F12）：读写 ``events.db`` 的 ``mail_queue`` 表。

``MAIL_SEND_DELAY_SECONDS`` 大于 0 时，``mail_send`` 审批通过后不立即 SMTP 发出，
而是把已构造好的邮件 MIME 字节与账号名写入队列；daemon 到点后发送。
窗口内可撤回（状态改为 ``cancelled``，并写入 F11 操作记录 result=cancelled）。

daemon 重启时调用 :func:`recover_on_startup`：未到点的继续等待，已过点的标记
``recovered_overdue`` 并在随后发送成功时补一条说明通知。

表结构::

    mail_queue(
        id TEXT PRIMARY KEY,
        created_at REAL,
        send_at REAL,
        status TEXT,              -- pending / sending / sent / cancelled / failed
        account_name TEXT,
        recipients TEXT,          -- JSON 数组
        recipient_contacts TEXT,  -- JSON 数组 [[display_name, address]]
        message_bytes BLOB,       -- 已构造的 MIME 邮件
        message_id TEXT,
        reply_to_uid INTEGER,
        attachments TEXT,         -- JSON 数组（附件文件名）
        session_id TEXT,
        turn_id TEXT,
        approved_by TEXT,
        summary TEXT,
        target TEXT,
        notification_id TEXT,
        action_id TEXT,
        recovered_overdue INTEGER DEFAULT 0,
        detail TEXT,
        completed_at REAL
    )
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

from . import actions as actions_store
from . import notifications as notifications_store
from .schedule import default_db_path

logger = logging.getLogger(__name__)

STATUS_PENDING = "pending"
STATUS_SENDING = "sending"
STATUS_SENT = "sent"
STATUS_CANCELLED = "cancelled"
STATUS_FAILED = "failed"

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


#: 后续版本补过的 mail_queue 列（幂等迁移用；id 是主键，不参与补列）。
_MAIL_QUEUE_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("created_at", "REAL"),
    ("send_at", "REAL"),
    ("status", "TEXT"),
    ("account_name", "TEXT"),
    ("recipients", "TEXT"),
    ("recipient_contacts", "TEXT"),
    ("message_bytes", "BLOB"),
    ("message_id", "TEXT"),
    ("reply_to_uid", "INTEGER"),
    ("attachments", "TEXT"),
    ("session_id", "TEXT"),
    ("turn_id", "TEXT"),
    ("approved_by", "TEXT"),
    ("summary", "TEXT"),
    ("target", "TEXT"),
    ("notification_id", "TEXT"),
    ("action_id", "TEXT"),
    ("recovered_overdue", "INTEGER DEFAULT 0"),
    ("detail", "TEXT"),
    ("completed_at", "REAL"),
)


def _inspect_mail_queue_schema(path: Path) -> tuple[bool, list[tuple[str, str]]]:
    """检查旧库是否需要创建/补列，返回 (是否迁移, 缺失列)。"""
    connection = sqlite3.connect(str(path))
    try:
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        app_tables = {name for name in tables if not name.startswith("sqlite_")}
        if "mail_queue" not in app_tables:
            # 旧库（含其它表）缺 mail_queue 表：新建表前先备份；空库不算迁移。
            return bool(app_tables), []
        columns = {
            str(row[1])
            for row in connection.execute("PRAGMA table_info(mail_queue)").fetchall()
        }
        missing = [
            (name, ddl)
            for name, ddl in _MAIL_QUEUE_MIGRATION_COLUMNS
            if name not in columns
        ]
        return bool(missing), missing
    finally:
        connection.close()


def _backup_before_migration(path: Path) -> None:
    """迁移前按 daemon.backups 的备份逻辑打包数据目录（失败只记日志）。"""
    try:
        from .backups import create_daily_backup

        base = path.parent
        if base.name == "daemon":
            base = base.parent
        create_daily_backup(base)
    except Exception as exc:  # noqa: BLE001 - 备份失败不阻止迁移
        logger.warning("发送队列表迁移前备份失败（已忽略）：%s", exc)


def _ensure_schema(db_path: Path | None = None) -> None:
    path = Path(db_path) if db_path is not None else default_db_path()
    key = str(path.resolve())
    with _SCHEMA_LOCK:
        if key in _INITIALIZED and path.exists():
            return
        needs_backup = False
        missing_columns: list[tuple[str, str]] = []
        if path.exists() and path.stat().st_size > 0:
            try:
                needs_backup, missing_columns = _inspect_mail_queue_schema(path)
            except sqlite3.Error:
                needs_backup, missing_columns = False, []
        if needs_backup:
            _backup_before_migration(path)
        with _connection(path) as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS mail_queue (
                    id TEXT PRIMARY KEY,
                    created_at REAL,
                    send_at REAL,
                    status TEXT,
                    account_name TEXT,
                    recipients TEXT,
                    recipient_contacts TEXT,
                    message_bytes BLOB,
                    message_id TEXT,
                    reply_to_uid INTEGER,
                    attachments TEXT,
                    session_id TEXT,
                    turn_id TEXT,
                    approved_by TEXT,
                    summary TEXT,
                    target TEXT,
                    notification_id TEXT,
                    action_id TEXT,
                    recovered_overdue INTEGER DEFAULT 0,
                    detail TEXT,
                    completed_at REAL
                );
                CREATE INDEX IF NOT EXISTS mail_queue_due_idx
                    ON mail_queue(status, send_at);
                """
            )
            for name, ddl in missing_columns:
                connection.execute(f"ALTER TABLE mail_queue ADD COLUMN {name} {ddl}")
        _INITIALIZED.add(key)


def _json_list(value: Any) -> list[Any]:
    try:
        parsed = json.loads(value or "[]")
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    contacts_raw = _json_list(row["recipient_contacts"])
    contacts: list[list[str]] = []
    for entry in contacts_raw:
        if isinstance(entry, (list, tuple)) and len(entry) >= 2:
            contacts.append([str(entry[0] or ""), str(entry[1] or "")])
    raw_bytes = row["message_bytes"]
    return {
        "id": str(row["id"]),
        "created_at": float(row["created_at"] or 0.0),
        "send_at": float(row["send_at"] or 0.0),
        "status": str(row["status"] or STATUS_PENDING),
        "account_name": str(row["account_name"] or ""),
        "recipients": [str(item) for item in _json_list(row["recipients"])],
        "recipient_contacts": contacts,
        "message_bytes": bytes(raw_bytes) if raw_bytes is not None else b"",
        "message_id": str(row["message_id"] or ""),
        "reply_to_uid": (
            int(row["reply_to_uid"]) if row["reply_to_uid"] is not None else None
        ),
        "attachments": [str(item) for item in _json_list(row["attachments"])],
        "session_id": (
            str(row["session_id"]) if row["session_id"] is not None else None
        ),
        "turn_id": str(row["turn_id"]) if row["turn_id"] is not None else None,
        "approved_by": str(row["approved_by"] or ""),
        "summary": str(row["summary"] or ""),
        "target": str(row["target"] or ""),
        "notification_id": (
            str(row["notification_id"])
            if row["notification_id"] is not None
            else None
        ),
        "action_id": (
            str(row["action_id"]) if row["action_id"] is not None else None
        ),
        "recovered_overdue": bool(row["recovered_overdue"]),
        "detail": str(row["detail"] or ""),
        "completed_at": (
            float(row["completed_at"]) if row["completed_at"] is not None else None
        ),
    }


def enqueue(
    account_name: str,
    recipients: list[str],
    message_bytes: bytes,
    *,
    message_id: str = "",
    reply_to_uid: int | None = None,
    attachments: list[str] | None = None,
    recipient_contacts: list[tuple[str, str]] | list[list[str]] | None = None,
    session_id: str | None = None,
    turn_id: str | None = None,
    approved_by: str = "",
    summary: str = "",
    target: str = "",
    delay_seconds: float,
    now: float | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """把一封已构造好的邮件写入发送队列，返回队列项。"""
    path = Path(db_path) if db_path is not None else default_db_path()
    _ensure_schema(path)
    created_at = float(now if now is not None else time.time())
    delay = float(delay_seconds)
    if delay < 0:
        delay = 0.0
    identifier = uuid.uuid4().hex
    contacts = [
        [str(item[0] or ""), str(item[1] or "")]
        for item in (recipient_contacts or [])
        if item and len(item) >= 2
    ]
    with _SCHEMA_LOCK, _connection(path) as connection:
        connection.execute(
            """
            INSERT INTO mail_queue(
                id, created_at, send_at, status, account_name, recipients,
                recipient_contacts, message_bytes, message_id, reply_to_uid,
                attachments, session_id, turn_id, approved_by, summary, target,
                notification_id, action_id, recovered_overdue, detail, completed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, 0, '', NULL)
            """,
            (
                identifier,
                created_at,
                created_at + delay,
                STATUS_PENDING,
                str(account_name or ""),
                json.dumps([str(item) for item in recipients], ensure_ascii=False),
                json.dumps(contacts, ensure_ascii=False),
                sqlite3.Binary(bytes(message_bytes)),
                str(message_id or ""),
                int(reply_to_uid) if reply_to_uid is not None else None,
                json.dumps([str(item) for item in (attachments or [])], ensure_ascii=False),
                session_id,
                turn_id,
                str(approved_by or ""),
                str(summary or ""),
                str(target or ""),
            ),
        )
    return get(identifier, db_path=path)  # type: ignore[return-value]


def get(queue_id: str, *, db_path: Path | None = None) -> dict[str, Any] | None:
    path = Path(db_path) if db_path is not None else default_db_path()
    try:
        _ensure_schema(path)
        with _connection(path) as connection:
            row = connection.execute(
                "SELECT * FROM mail_queue WHERE id = ?", (str(queue_id),)
            ).fetchone()
        return _row(row)
    except Exception as exc:  # noqa: BLE001 - 读失败返回 None
        logger.warning("读取发信队列项失败 id=%s：%s", queue_id, exc)
        return None


def list_all(*, db_path: Path | None = None) -> list[dict[str, Any]]:
    path = Path(db_path) if db_path is not None else default_db_path()
    try:
        _ensure_schema(path)
        with _connection(path) as connection:
            rows = connection.execute(
                "SELECT * FROM mail_queue ORDER BY send_at, id"
            ).fetchall()
        return [item for item in (_row(row) for row in rows) if item is not None]
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取发信队列失败：%s", exc)
        return []


def attach_action(
    queue_id: str, action_id: str, *, db_path: Path | None = None
) -> bool:
    """把 F11 action id 关联到队列项，便于撤回/发送后更新结果。"""
    path = Path(db_path) if db_path is not None else default_db_path()
    try:
        _ensure_schema(path)
        with _SCHEMA_LOCK, _connection(path) as connection:
            cursor = connection.execute(
                "UPDATE mail_queue SET action_id = ? WHERE id = ?",
                (str(action_id), str(queue_id)),
            )
            return int(cursor.rowcount or 0) > 0
    except Exception as exc:  # noqa: BLE001
        logger.warning("关联发信操作记录失败 id=%s：%s", queue_id, exc)
        return False


def set_notification(
    queue_id: str, notification_id: str, *, db_path: Path | None = None
) -> bool:
    path = Path(db_path) if db_path is not None else default_db_path()
    try:
        _ensure_schema(path)
        with _SCHEMA_LOCK, _connection(path) as connection:
            cursor = connection.execute(
                "UPDATE mail_queue SET notification_id = ? WHERE id = ?",
                (str(notification_id), str(queue_id)),
            )
            return int(cursor.rowcount or 0) > 0
    except Exception as exc:  # noqa: BLE001
        logger.warning("关联发信通知失败 id=%s：%s", queue_id, exc)
        return False


def pending_action_map(*, db_path: Path | None = None) -> dict[str, str]:
    """返回 ``action_id -> queue_id`` 映射（仅仍可撤回的 pending 项）。"""
    path = Path(db_path) if db_path is not None else default_db_path()
    try:
        _ensure_schema(path)
        with _connection(path) as connection:
            rows = connection.execute(
                "SELECT action_id, id FROM mail_queue "
                "WHERE status = ? AND action_id IS NOT NULL",
                (STATUS_PENDING,),
            ).fetchall()
        return {
            str(row["action_id"]): str(row["id"])
            for row in rows
            if row["action_id"]
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取待发送操作映射失败：%s", exc)
        return {}


def due(now: float | None = None, *, db_path: Path | None = None) -> list[dict[str, Any]]:
    path = Path(db_path) if db_path is not None else default_db_path()
    current = float(now if now is not None else time.time())
    try:
        _ensure_schema(path)
        with _connection(path) as connection:
            rows = connection.execute(
                "SELECT * FROM mail_queue WHERE status = ? AND send_at <= ? "
                "ORDER BY send_at, id",
                (STATUS_PENDING, current),
            ).fetchall()
        return [item for item in (_row(row) for row in rows) if item is not None]
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取到期发信队列失败：%s", exc)
        return []


RESULT_UNKNOWN = "unknown"
UNKNOWN_DETAIL = "结果未知，请到已发送里核实"


def _after_unknown(item: dict[str, Any], *, db_path: Path) -> None:
    """B3：上次进程在 SMTP 发送中途退出，结果未知时的记录与通知。"""
    action_id = item.get("action_id")
    updated = False
    if isinstance(action_id, str) and action_id:
        try:
            updated = actions_store.set_action_result(
                action_id, RESULT_UNKNOWN, db_path=db_path
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("更新发信操作记录失败：%s", exc)
    if not updated:
        recipients = ", ".join(str(addr) for addr in (item.get("recipients") or []))
        try:
            actions_store.record_action(
                "mail_send",
                {"to": recipients},
                {"ok": False},
                ["send_external"],
                summary=str(
                    item.get("summary")
                    or (f"发送邮件给 {recipients}" if recipients else "发送邮件")
                ),
                target=str(item.get("target") or recipients),
                session_id=item.get("session_id"),
                turn_id=item.get("turn_id"),
                approved_by=str(item.get("approved_by") or ""),
                result_status=RESULT_UNKNOWN,
                db_path=db_path,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("写入发信未知结果操作记录失败：%s", exc)
    notification_id = item.get("notification_id")
    if isinstance(notification_id, str) and notification_id:
        try:
            notifications_store.clear_notification_action(
                notification_id, db_path=db_path
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("清除通知撤回按钮失败 id=%s：%s", notification_id, exc)
    to_text = ", ".join(str(addr) for addr in (item.get("recipients") or []))
    try:
        notifications_store.add_notification(
            "邮件发送结果未知",
            f"重启时发现给 {to_text} 的邮件发送中途中断，结果未知，请到已发送里核实",
            "mail",
            item.get("session_id"),
            db_path=db_path,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("写入发信结果未知通知失败：%s", exc)


def recover_on_startup(
    now: float | None = None, *, db_path: Path | None = None
) -> int:
    """daemon 启动恢复：未到点的继续等，已过点的标记为重启补发。

    B3：上次进程停在 ``sending`` 的项可能已交给 SMTP，改为 ``failed`` 并通知
    「结果未知，请到已发送里核实」，不重新发送。

    返回标记为「已过点」的条数。
    """
    path = Path(db_path) if db_path is not None else default_db_path()
    current = float(now if now is not None else time.time())
    try:
        _ensure_schema(path)
        with _SCHEMA_LOCK, _connection(path) as connection:
            sending_rows = connection.execute(
                "SELECT * FROM mail_queue WHERE status = ?", (STATUS_SENDING,)
            ).fetchall()
            stuck = [
                item
                for item in (_row(row) for row in sending_rows)
                if item is not None
            ]
            if stuck:
                connection.execute(
                    "UPDATE mail_queue SET status = ?, detail = ?, completed_at = ? "
                    "WHERE status = ?",
                    (STATUS_FAILED, UNKNOWN_DETAIL, current, STATUS_SENDING),
                )
            cursor = connection.execute(
                "UPDATE mail_queue SET recovered_overdue = 1 "
                "WHERE status = ? AND send_at <= ?",
                (STATUS_PENDING, current),
            )
            overdue = int(cursor.rowcount or 0)
        for item in stuck:
            _after_unknown(item, db_path=path)
        return overdue
    except Exception as exc:  # noqa: BLE001
        logger.warning("恢复发信队列失败：%s", exc)
        return 0


def _claim(queue_id: str, *, db_path: Path | None = None) -> dict[str, Any] | None:
    path = Path(db_path) if db_path is not None else default_db_path()
    with _SCHEMA_LOCK, _connection(path) as connection:
        cursor = connection.execute(
            "UPDATE mail_queue SET status = ? WHERE id = ? AND status = ?",
            (STATUS_SENDING, str(queue_id), STATUS_PENDING),
        )
        if int(cursor.rowcount or 0) <= 0:
            return None
    return get(queue_id, db_path=path)


def _finish(
    queue_id: str,
    status: str,
    *,
    detail: str = "",
    completed_at: float | None = None,
    db_path: Path | None = None,
) -> bool:
    path = Path(db_path) if db_path is not None else default_db_path()
    finished = float(completed_at if completed_at is not None else time.time())
    try:
        with _SCHEMA_LOCK, _connection(path) as connection:
            cursor = connection.execute(
                "UPDATE mail_queue SET status = ?, detail = ?, completed_at = ? "
                "WHERE id = ?",
                (status, str(detail or ""), finished, str(queue_id)),
            )
            return int(cursor.rowcount or 0) > 0
    except Exception as exc:  # noqa: BLE001
        logger.warning("更新发信队列状态失败 id=%s：%s", queue_id, exc)
        return False


def record_cancelled_action(item: dict[str, Any]) -> None:
    """把撤回写入 F11 操作记录（更新原行，必要时补写一行 result=cancelled）。"""
    action_id = item.get("action_id")
    if isinstance(action_id, str) and action_id:
        if actions_store.set_action_result(action_id, "cancelled"):
            return
    recipients = ", ".join(str(addr) for addr in (item.get("recipients") or []))
    actions_store.record_action(
        "mail_send",
        {"to": recipients},
        {"ok": False},
        ["send_external"],
        summary=str(item.get("summary") or (f"发送邮件给 {recipients}" if recipients else "发送邮件")),
        target=str(item.get("target") or recipients),
        session_id=item.get("session_id"),
        turn_id=item.get("turn_id"),
        approved_by=str(item.get("approved_by") or ""),
        result_status=STATUS_CANCELLED,
    )


def withdraw(
    queue_id: str,
    *,
    now: float | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """撤回一条仍在窗口内的发信队列项。

    返回 ``{"ok": True, ...}``；失败时带 ``code``（not_found / conflict）与 error。
    """
    path = Path(db_path) if db_path is not None else default_db_path()
    try:
        _ensure_schema(path)
        current = float(now if now is not None else time.time())
        with _SCHEMA_LOCK, _connection(path) as connection:
            cursor = connection.execute(
                "UPDATE mail_queue SET status = ?, completed_at = ? "
                "WHERE id = ? AND status = ?",
                (STATUS_CANCELLED, current, str(queue_id), STATUS_PENDING),
            )
            updated = int(cursor.rowcount or 0) > 0
        item = get(queue_id, db_path=path)
        if item is None:
            return {"ok": False, "code": "not_found", "error": "发信队列项不存在"}
        if not updated:
            status = item["status"]
            if status == STATUS_CANCELLED:
                return {"ok": False, "code": "conflict", "error": "邮件已撤回"}
            if status == STATUS_SENT:
                return {"ok": False, "code": "conflict", "error": "邮件已发出，无法撤回"}
            return {"ok": False, "code": "conflict", "error": "邮件已进入发送流程，无法撤回"}

        try:
            record_cancelled_action(item)
        except Exception as exc:  # noqa: BLE001 - 记录失败不阻断撤回
            logger.warning("写入撤回操作记录失败 id=%s：%s", queue_id, exc)
        notification_id = item.get("notification_id")
        if isinstance(notification_id, str) and notification_id:
            try:
                notifications_store.clear_notification_action(notification_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("清除通知撤回按钮失败 id=%s：%s", notification_id, exc)
        return {"ok": True, "id": str(queue_id), "item": item}
    except Exception as exc:  # noqa: BLE001
        logger.warning("撤回发信失败 id=%s：%s", queue_id, exc)
        return {"ok": False, "code": "error", "error": f"撤回失败：{exc}"}


def _after_sent(item: dict[str, Any]) -> None:
    recipients = [str(addr) for addr in (item.get("recipients") or [])]
    try:
        from tools.mail_contacts import record_sent

        record_sent(recipients)
    except Exception as exc:  # noqa: BLE001 - 发送日志失败不影响已发送结果
        logger.warning("写入发送日志失败：%s", exc)
    try:
        from tools import contact_tools

        for display_name, address in item.get("recipient_contacts") or []:
            if display_name:
                contact_tools.set_contact_name(address, display_name)
    except Exception as exc:  # noqa: BLE001
        logger.warning("更新联系人名字失败：%s", exc)

    action_id = item.get("action_id")
    if isinstance(action_id, str) and action_id:
        try:
            actions_store.set_action_result(action_id, "ok")
        except Exception as exc:  # noqa: BLE001
            logger.warning("更新发信操作记录失败：%s", exc)
    notification_id = item.get("notification_id")
    if isinstance(notification_id, str) and notification_id:
        try:
            notifications_store.clear_notification_action(notification_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("清除通知撤回按钮失败：%s", exc)
    if item.get("recovered_overdue"):
        to_text = ", ".join(recipients)
        try:
            notifications_store.add_notification(
                "邮件已发出（重启恢复）",
                f"重启恢复：原定发送时间已过，已立即发出给 {to_text}",
                "mail",
                item.get("session_id"),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("写入重启恢复通知失败：%s", exc)


def _after_failed(item: dict[str, Any], detail: str) -> None:
    action_id = item.get("action_id")
    if isinstance(action_id, str) and action_id:
        try:
            actions_store.set_action_result(action_id, "error")
        except Exception as exc:  # noqa: BLE001
            logger.warning("更新发信操作记录失败：%s", exc)
    notification_id = item.get("notification_id")
    if isinstance(notification_id, str) and notification_id:
        try:
            notifications_store.clear_notification_action(notification_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("清除通知撤回按钮失败：%s", exc)
    to_text = ", ".join(str(addr) for addr in (item.get("recipients") or []))
    try:
        notifications_store.add_notification(
            "邮件发送失败",
            f"延迟发送给 {to_text} 失败：{detail}",
            "mail",
            item.get("session_id"),
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("写入发信失败通知失败：%s", exc)


def _default_send(entry: dict[str, Any]) -> dict[str, Any]:
    from tools import mail_tools

    return mail_tools.send_queued_message(
        entry.get("account_name") or "", entry.get("message_bytes") or b""
    )


def process_due(
    now: float | None = None,
    *,
    send_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """发送所有已到点的队列项，返回每项处理结果。"""
    path = Path(db_path) if db_path is not None else default_db_path()
    current = float(now if now is not None else time.time())
    due_items = due(current, db_path=path)
    sender = send_fn if send_fn is not None else _default_send
    results: list[dict[str, Any]] = []
    for candidate in due_items:
        item = _claim(str(candidate["id"]), db_path=path)
        if item is None:
            continue
        try:
            outcome = sender(item)
        except Exception as exc:  # noqa: BLE001 - 单封异常不影响后续队列项
            outcome = {"ok": False, "message": f"发送异常：{exc}"}
        if isinstance(outcome, dict) and outcome.get("ok"):
            _finish(str(item["id"]), STATUS_SENT, completed_at=current, db_path=path)
            _after_sent(item)
            results.append({"id": item["id"], "status": STATUS_SENT})
        else:
            detail = ""
            if isinstance(outcome, dict):
                detail = str(outcome.get("message") or outcome.get("error") or "")
            detail = detail or "发送失败"
            _finish(
                str(item["id"]),
                STATUS_FAILED,
                detail=detail,
                completed_at=current,
                db_path=path,
            )
            _after_failed(item, detail)
            results.append(
                {"id": item["id"], "status": STATUS_FAILED, "error": detail}
            )
    return results


__all__ = [
    "STATUS_CANCELLED",
    "STATUS_FAILED",
    "STATUS_PENDING",
    "STATUS_SENDING",
    "STATUS_SENT",
    "attach_action",
    "due",
    "enqueue",
    "get",
    "list_all",
    "pending_action_map",
    "process_due",
    "recover_on_startup",
    "set_notification",
    "withdraw",
]
