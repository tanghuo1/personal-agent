"""C1 离线待批：需要确认而没人确认时保存「待批准操作」。

表 ``parked_actions`` 存在 ``events.db`` 中，**不加**指向 ``sessions`` 的外键：
store 连接开启 ``PRAGMA foreign_keys = ON``，而待批准操作在会话删除后仍要保留、
仍可批准或拒绝。状态：pending / approved / rejected / expired / executed / failed。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .parked_mail import (
    MAIL_PREVIEW_VERSION,
    PREVIEW_UPDATED_RESULT,
    fail_outdated_mail_previews as _fail_outdated_mail_previews,
    notify_outdated_mail_previews as _notify_outdated_mail_previews,
    prepare_parked_params as _prepare_parked_params,
)
from .parked_calendar import display_preview as _display_preview
from .schedule import default_db_path

logger = logging.getLogger("daemon.parked")

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_EXPIRED = "expired"
STATUS_EXECUTED = "executed"
STATUS_FAILED = "failed"

TRIGGER_TIMEOUT = "timeout"
TRIGGER_GUARD = "guard"
TRIGGERS = frozenset({TRIGGER_TIMEOUT, TRIGGER_GUARD})

EXPIRY_DAYS = 7
EXPIRY_SECONDS = EXPIRY_DAYS * 86400

PARKED_MESSAGE = (
    "已存为待批准操作，用户批准后执行；不要重试，也不要换别的工具绕过"
)
CRASH_RECOVERY_RESULT = "批准后执行中断，未确认是否完成，请检查"

_SCHEMA_LOCK = threading.RLock()
_INITIALIZED: set[str] = set()

_PARKED_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("session_id", "TEXT"),
    ("turn_id", "TEXT"),
    ("schedule_id", "TEXT"),
    ("tool", "TEXT"),
    ("params", "TEXT"),
    ("preview", "TEXT"),
    ("snapshot", "TEXT NOT NULL DEFAULT '{}'"),
    ("attachments_sha256", "TEXT"),
    ("capabilities", "TEXT"),
    ("taint_sources", "TEXT"),
    ("trigger", "TEXT"),
    ("created_at", "REAL"),
    ("decided_at", "REAL"),
    ("expires_at", "REAL"),
    ("status", "TEXT"),
    ("result", "TEXT"),
)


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


def _inspect_parked_schema(path: Path) -> tuple[bool, list[tuple[str, str]]]:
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
        if "parked_actions" not in app_tables:
            # 旧库（含其它表）缺 parked_actions 表：新建表前先备份；空库不算迁移。
            return bool(app_tables), []
        columns = {
            str(row[1])
            for row in connection.execute(
                "PRAGMA table_info(parked_actions)"
            ).fetchall()
        }
        missing = [
            (name, ddl)
            for name, ddl in _PARKED_MIGRATION_COLUMNS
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
        logger.warning("待批准操作表迁移前备份失败（已忽略）：%s", exc)


def ensure_schema(db_path: Path | None = None) -> None:
    path = Path(db_path) if db_path is not None else default_db_path()
    key = str(path.resolve())
    with _SCHEMA_LOCK:
        if key in _INITIALIZED and path.exists():
            return
        needs_backup = False
        missing_columns: list[tuple[str, str]] = []
        if path.exists() and path.stat().st_size > 0:
            try:
                needs_backup, missing_columns = _inspect_parked_schema(path)
            except sqlite3.Error:
                needs_backup, missing_columns = False, []
        if needs_backup:
            _backup_before_migration(path)
        with _connection(path) as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS parked_actions (
                    id TEXT PRIMARY KEY,
                    session_id TEXT,
                    turn_id TEXT,
                    schedule_id TEXT,
                    tool TEXT NOT NULL,
                    params TEXT NOT NULL,
                    preview TEXT NOT NULL DEFAULT '{}',
                    snapshot TEXT NOT NULL DEFAULT '{}',
                    attachments_sha256 TEXT NOT NULL DEFAULT '[]',
                    capabilities TEXT NOT NULL DEFAULT '[]',
                    taint_sources TEXT NOT NULL DEFAULT '[]',
                    trigger TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    decided_at REAL,
                    expires_at REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    result TEXT NOT NULL DEFAULT ''
                );
                """
            )
            # 半迁移的旧表缺列时先补列，再建引用这些列的索引。
            for name, ddl in missing_columns:
                connection.execute(
                    f"ALTER TABLE parked_actions ADD COLUMN {name} {ddl}"
                )
            connection.executescript(
                """
                CREATE INDEX IF NOT EXISTS parked_actions_status_idx
                    ON parked_actions(status, expires_at);
                CREATE INDEX IF NOT EXISTS parked_actions_session_idx
                    ON parked_actions(session_id, status);
                """
            )
        _INITIALIZED.add(key)


def _loads(raw: Any, default: Any) -> Any:
    if isinstance(raw, (list, dict)):
        return raw
    if not isinstance(raw, str) or not raw:
        return default
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def _full_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    params = _loads(row["params"], {})
    preview = _loads(row["preview"], {})
    snapshot = _loads(row["snapshot"], {})
    attachments = _loads(row["attachments_sha256"], [])
    capabilities = _loads(row["capabilities"], [])
    taint_sources = _loads(row["taint_sources"], [])
    return {
        "id": str(row["id"]),
        "sessionId": str(row["session_id"]) if row["session_id"] is not None else None,
        "turnId": str(row["turn_id"]) if row["turn_id"] is not None else None,
        "scheduleId": (
            str(row["schedule_id"]) if row["schedule_id"] is not None else None
        ),
        "tool": str(row["tool"] or ""),
        "params": params if isinstance(params, dict) else {},
        "preview": preview if isinstance(preview, dict) else {},
        "snapshot": snapshot if isinstance(snapshot, dict) else {},
        "attachmentsSha256": attachments if isinstance(attachments, list) else [],
        "capabilities": [str(item) for item in capabilities]
        if isinstance(capabilities, list)
        else [],
        "taintSources": taint_sources if isinstance(taint_sources, list) else [],
        "trigger": str(row["trigger"] or ""),
        "createdAt": float(row["created_at"] or 0.0),
        "decidedAt": (
            float(row["decided_at"]) if row["decided_at"] is not None else None
        ),
        "expiresAt": float(row["expires_at"] or 0.0),
        "status": str(row["status"] or STATUS_PENDING),
        "result": str(row["result"] or ""),
    }


def public_payload(
    row: dict[str, Any], *, session_exists: bool | None = None
) -> dict[str, Any]:
    """接口/前端可见字段：只含预览、来源、时间与状态，绝不返回原始 params。"""
    payload = {
        "id": row["id"],
        "sessionId": row.get("sessionId"),
        "scheduleId": row.get("scheduleId"),
        "tool": row.get("tool", ""),
        "preview": _display_preview(row),
        "capabilities": list(row.get("capabilities") or []),
        "taintSources": list(row.get("taintSources") or []),
        "trigger": row.get("trigger", ""),
        "createdAt": row.get("createdAt", 0.0),
        "decidedAt": row.get("decidedAt"),
        "expiresAt": row.get("expiresAt", 0.0),
        "status": row.get("status", STATUS_PENDING),
        "result": row.get("result", ""),
    }
    if session_exists is not None:
        payload["sessionDeleted"] = not session_exists
    return payload


def get_parked(
    parked_id: str, *, db_path: Path | None = None, public: bool = False
) -> dict[str, Any] | None:
    path = Path(db_path) if db_path is not None else default_db_path()
    try:
        ensure_schema(path)
        with _connection(path) as connection:
            row = connection.execute(
                "SELECT * FROM parked_actions WHERE id = ?", (str(parked_id),)
            ).fetchone()
            full = _full_row(row)
            if full is None:
                return None
            if not public:
                return full
            exists = _session_exists(connection, full.get("sessionId"))
        return public_payload(full, session_exists=exists)
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取待批准操作失败 id=%s：%s", parked_id, exc)
        return None


def _session_exists(connection: sqlite3.Connection, session_id: str | None) -> bool:
    if not session_id:
        return False
    try:
        row = connection.execute(
            "SELECT 1 FROM sessions WHERE id = ?", (str(session_id),)
        ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False


def list_parked(
    *,
    db_path: Path | None = None,
    now: float | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """列出待批准操作（先顺带把过期行标为 expired）；不返回原始 params。"""
    path = Path(db_path) if db_path is not None else default_db_path()
    try:
        ensure_schema(path)
        expire_pending(now=now, db_path=path)
        try:
            bound = max(1, min(int(limit), 500))
        except (TypeError, ValueError):
            bound = 200
        with _connection(path) as connection:
            rows = connection.execute(
                "SELECT * FROM parked_actions ORDER BY created_at DESC, id DESC LIMIT ?",
                (bound,),
            ).fetchall()
            result: list[dict[str, Any]] = []
            for raw in rows:
                full = _full_row(raw)
                if full is None:
                    continue
                exists = _session_exists(connection, full.get("sessionId"))
                result.append(public_payload(full, session_exists=exists))
        return result
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取待批准列表失败：%s", exc)
        return []


def expire_pending(
    *, now: float | None = None, db_path: Path | None = None
) -> int:
    """把 7 天未处理的 pending 行改为 expired，返回更新行数。"""
    path = Path(db_path) if db_path is not None else default_db_path()
    current = float(now if now is not None else time.time())
    try:
        ensure_schema(path)
        with _SCHEMA_LOCK, _connection(path) as connection:
            cursor = connection.execute(
                "UPDATE parked_actions SET status = ?, decided_at = ? "
                "WHERE status = ? AND expires_at <= ?",
                (STATUS_EXPIRED, current, STATUS_PENDING, current),
            )
            return int(cursor.rowcount or 0)
    except Exception as exc:  # noqa: BLE001
        logger.warning("清理过期待批准操作失败：%s", exc)
        return 0


def count_pending_readonly(*, db_path: Path | None = None) -> int | None:
    """只读统计 pending 待批准数（SQLite mode=ro，不建表）。

    库或表不存在返回 0；读取失败返回 None（调用方按「非静默」保守处理）。
    """
    path = Path(db_path) if db_path is not None else default_db_path()
    if not path.is_file():
        return 0
    connection: sqlite3.Connection | None = None
    try:
        uri = path.resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=5.0)
        table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'parked_actions'"
        ).fetchone()
        if table is None:
            return 0
        row = connection.execute(
            "SELECT COUNT(*) FROM parked_actions WHERE status = ?",
            (STATUS_PENDING,),
        ).fetchone()
        return int(row[0]) if row is not None else 0
    except sqlite3.Error as exc:
        logger.warning("只读统计待批准操作失败：%s", exc)
        return None
    finally:
        if connection is not None:
            connection.close()


def recover_on_startup(*, db_path: Path | None = None) -> int:
    """启动恢复：approved 行一律标 failed（绝不自动重跑），并顺带清理过期。

    A1：过期清理之后，把预览里没有 ``version: 2`` 的 ``mail_send`` pending 行
    标为 failed（旧预览漏掉 HTML、解析后的收件人、账户与回复），通知只发一次
    （多行合成一条）；重复启动幂等。
    """
    path = Path(db_path) if db_path is not None else default_db_path()
    failed = 0
    try:
        ensure_schema(path)
        with _SCHEMA_LOCK, _connection(path) as connection:
            cursor = connection.execute(
                "UPDATE parked_actions SET status = ?, result = ? WHERE status = ?",
                (STATUS_FAILED, CRASH_RECOVERY_RESULT, STATUS_APPROVED),
            )
            failed = int(cursor.rowcount or 0)
        expire_pending(db_path=path)
        outdated = _fail_outdated_mail_previews(path)
        if outdated:
            _notify_outdated_mail_previews(outdated, path)
            failed += len(outdated)
    except Exception as exc:  # noqa: BLE001
        logger.warning("启动恢复待批准操作失败：%s", exc)
    return failed


def _normalized_params(params: dict[str, Any]) -> str:
    clean = {key: value for key, value in params.items() if key != "confirm"}
    return json.dumps(clean, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _attachment_digests(raw_attachments: Any) -> list[dict[str, str]]:
    """停放时记录每个附件的路径、名称与 sha256；批准执行前重新比对。"""
    if not isinstance(raw_attachments, list):
        return []
    digests: list[dict[str, str]] = []
    for raw_path in raw_attachments:
        if not isinstance(raw_path, str) or not raw_path.strip():
            continue
        path_text = raw_path.strip()
        name = re.split(r"[\\/]", path_text)[-1]
        sha = ""
        try:
            from tools.file_tools import _resolve_in_root

            target, error = _resolve_in_root(path_text)
            if target is not None and not error and target.is_file():
                sha = hashlib.sha256(target.read_bytes()).hexdigest()
                name = target.name or name
        except Exception:  # noqa: BLE001 - 计算失败按空摘要，执行前比对会失败
            sha = ""
        digests.append({"path": path_text, "name": name, "sha256": sha})
    return digests


def _taint_sources_from(denial: dict[str, Any] | None) -> list[dict[str, str]]:
    data = denial.get("data") if isinstance(denial, dict) else None
    raw = data.get("taint_sources") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        try:
            from tools import registry

            raw = registry.current_taint_sources()
        except Exception:  # noqa: BLE001
            raw = []
    result: list[dict[str, str]] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        source = str(item.get("source") or "").strip()
        if not source:
            continue
        result.append({"tool": str(item.get("tool") or ""), "source": source})
    return result[-10:]


def _capabilities_for(tool: str, params: dict[str, Any]) -> list[str]:
    try:
        from tools import registry

        spec = registry.TOOL_REGISTRY.get(tool)
        if spec is None:
            return []
        return sorted(registry.effective_capabilities(spec, params))
    except Exception:  # noqa: BLE001
        return []


def _action_label(tool: str, params: dict[str, Any]) -> str:
    if tool == "mail_send":
        raw = params.get("to")
        recipients: list[str] = []
        if isinstance(raw, str):
            recipients = [item.strip() for item in raw.split(",") if item.strip()]
        elif isinstance(raw, (list, tuple)):
            recipients = [str(item).strip() for item in raw if str(item).strip()]
        if recipients:
            return f"给 {', '.join(recipients)} 发邮件"
        return "发送邮件"
    if tool == "calendar_add":
        title = params.get("title")
        if isinstance(title, str) and title.strip():
            return f"添加日程「{title.strip()}」"
        return "添加日程"
    return f"执行 {tool}"


def _notify_parked(
    row: dict[str, Any],
    *,
    count: int,
    agent_schedule: bool,
    db_path: Path,
) -> None:
    try:
        from . import notifications as notifications_store

        label = _action_label(row["tool"], row["params"])
        title = f"有 {count} 件事等你批准：{label}"
        if agent_schedule:
            body = (
                f"定时任务需要确认：由助手创建的定时任务请求执行 {row['tool']}，"
                "已存为待批准操作，点击查看并批准或拒绝。"
            )
        else:
            body = "已存为待批准操作，点击查看完整预览并批准或拒绝。"
        notifications_store.add_notification(
            title,
            body,
            "parked",
            row.get("sessionId"),
            schedule_id=row.get("scheduleId"),
            action_label="查看",
            action_ref=row["id"],
            db_path=db_path,
        )
    except Exception as exc:  # noqa: BLE001 - 通知失败不能影响停放
        logger.warning("写入待批准通知失败 id=%s：%s", row.get("id"), exc)


def park_action(
    tool: str,
    params: dict[str, Any] | None,
    *,
    session_id: str | None = None,
    turn_id: str | None = None,
    schedule_id: str | None = None,
    trigger: str = TRIGGER_GUARD,
    denial: dict[str, Any] | None = None,
    preview: dict[str, Any] | None = None,
    db_path: Path | None = None,
    now: float | None = None,
    agent_schedule: bool = False,
    notify: bool = True,
) -> dict[str, Any]:
    """写一条待批准行（去重：同工具+同参数+同会话/同定时任务已有 pending）。

    返回完整行字典（含 id / preview / status 等）；去重命中时返回已有行。
    """
    try:
        from tools import registry

        if tool not in registry.PARKABLE_TOOLS:
            raise ValueError(f"工具不在待批准白名单内：{tool}")
    except ValueError:
        raise
    except Exception:  # noqa: BLE001
        pass
    path = Path(db_path) if db_path is not None else default_db_path()
    values = dict(params) if isinstance(params, dict) else {}
    # A1：解析、读原信与白名单检查都在去重和拿 _SCHEMA_LOCK 之前完成。
    preview_context = _prepare_parked_params(str(tool), values)
    ensure_schema(path)
    current = float(now if now is not None else time.time())
    expire_pending(now=current, db_path=path)
    normalized = _normalized_params(values)

    with _SCHEMA_LOCK, _connection(path) as connection:
        candidates = connection.execute(
            "SELECT * FROM parked_actions WHERE tool = ? AND status = ? "
            "AND expires_at > ? ORDER BY created_at DESC, id DESC",
            (str(tool), STATUS_PENDING, current),
        ).fetchall()
        for raw in candidates:
            existing = _full_row(raw)
            if existing is None:
                continue
            if _normalized_params(existing.get("params") or {}) != normalized:
                continue
            same_session = (
                session_id is not None
                and existing.get("sessionId") is not None
                and existing["sessionId"] == session_id
            )
            same_schedule = (
                schedule_id is not None
                and existing.get("scheduleId") is not None
                and existing["scheduleId"] == schedule_id
            )
            if same_session or same_schedule:
                return existing

        if preview is None:
            try:
                from tools import approval_previews

                preview = approval_previews.build_parked_preview(
                    tool, values, context=preview_context
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("生成待批准预览失败 tool=%s：%s", tool, exc)
                preview = None
        preview_dict = dict(preview) if isinstance(preview, dict) else {}
        if tool == "mail_send":
            preview_dict.setdefault("version", MAIL_PREVIEW_VERSION)
        snapshot_value = (
            preview_context.get("snapshot")
            if isinstance(preview_context, dict)
            and isinstance(preview_context.get("snapshot"), dict)
            else {}
        )
        trigger_value = trigger if trigger in TRIGGERS else TRIGGER_GUARD
        parked_id = uuid.uuid4().hex
        expires_at = current + EXPIRY_SECONDS
        attachments = (
            _attachment_digests(values.get("attachments"))
            if tool == "mail_send"
            else []
        )
        capabilities = _capabilities_for(tool, values)
        taint_sources = _taint_sources_from(denial)
        connection.execute(
            """
            INSERT INTO parked_actions(
                id, session_id, turn_id, schedule_id, tool, params, preview,
                snapshot, attachments_sha256, capabilities, taint_sources,
                trigger, created_at, decided_at, expires_at, status, result
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, '')
            """,
            (
                parked_id,
                session_id,
                turn_id,
                schedule_id,
                str(tool),
                json.dumps(values, ensure_ascii=False),
                json.dumps(preview_dict, ensure_ascii=False),
                json.dumps(snapshot_value, ensure_ascii=False),
                json.dumps(attachments, ensure_ascii=False),
                json.dumps(capabilities, ensure_ascii=False),
                json.dumps(taint_sources, ensure_ascii=False),
                trigger_value,
                current,
                expires_at,
                STATUS_PENDING,
            ),
        )
        # 合并通知里的数量：同一会话/同一定时任务当前 pending 总数。
        if session_id is not None:
            count_row = connection.execute(
                "SELECT COUNT(*) AS n FROM parked_actions "
                "WHERE status = ? AND session_id = ?",
                (STATUS_PENDING, session_id),
            ).fetchone()
        elif schedule_id is not None:
            count_row = connection.execute(
                "SELECT COUNT(*) AS n FROM parked_actions "
                "WHERE status = ? AND schedule_id = ?",
                (STATUS_PENDING, schedule_id),
            ).fetchone()
        else:
            count_row = connection.execute(
                "SELECT COUNT(*) AS n FROM parked_actions WHERE status = ?",
                (STATUS_PENDING,),
            ).fetchone()
        count = int(count_row["n"]) if count_row is not None else 1

    row = get_parked(parked_id, db_path=path)
    if row is None:  # pragma: no cover - 刚插入的行走不到这里
        raise RuntimeError("待批准行写入后无法读取")
    if notify:
        _notify_parked(row, count=count, agent_schedule=agent_schedule, db_path=path)
    return row


def parked_result(row: dict[str, Any]) -> dict[str, Any]:
    """两条触发路径给模型/内核的统一结果。"""
    return {
        "ok": False,
        "data": {
            "error_code": "parked",
            "side_effect_state": "none",
            "parked_id": str(row.get("id") or ""),
            "tool": str(row.get("tool") or ""),
            "capabilities": list(row.get("capabilities") or []),
            "taint_sources": list(row.get("taintSources") or []),
        },
        "message": PARKED_MESSAGE,
    }


def approve_parked(
    parked_id: str, *, db_path: Path | None = None, now: float | None = None
) -> dict[str, Any]:
    """原子 claim 一条 pending 行并执行；并发批准只有一次成功。

    返回 ``{"ok": True, "parked": ..., "result": ...}``（工具执行失败时
    ``ok=False`` 但已成功 claim 并落 failed）；claim 失败时带 ``code``：
    not_found / conflict / expired。
    """
    from .parked_execute import _update_result, execute_parked_row

    path = Path(db_path) if db_path is not None else default_db_path()
    current = float(now if now is not None else time.time())
    try:
        ensure_schema(path)
        expire_pending(now=current, db_path=path)
        with _SCHEMA_LOCK, _connection(path) as connection:
            cursor = connection.execute(
                "UPDATE parked_actions SET status = ?, decided_at = ? "
                "WHERE id = ? AND status = ? AND expires_at > ?",
                (STATUS_APPROVED, current, str(parked_id), STATUS_PENDING, current),
            )
            claimed = int(cursor.rowcount or 0) > 0
        if not claimed:
            row = get_parked(parked_id, db_path=path)
            if row is None:
                return {"ok": False, "code": "not_found", "error": "待批准操作不存在"}
            if row["status"] == STATUS_PENDING and row["expiresAt"] <= current:
                _update_result(parked_id, STATUS_EXPIRED, row.get("result") or "", db_path=path)
                return {"ok": False, "code": "expired", "error": "待批准操作已过期"}
            if row["status"] == STATUS_EXPIRED:
                return {"ok": False, "code": "expired", "error": "待批准操作已过期"}
            return {
                "ok": False,
                "code": "conflict",
                "error": f"待批准操作已处理（{row['status']}）",
            }
        row = get_parked(parked_id, db_path=path)
        if row is None:
            return {"ok": False, "code": "not_found", "error": "待批准操作不存在"}
        result = execute_parked_row(row, db_path=path)
        updated = get_parked(parked_id, db_path=path, public=True)
        ok = bool(result.get("ok"))
        return {
            "ok": ok,
            "parked": updated,
            "result": result,
        }
    except Exception as exc:  # noqa: BLE001
        logger.exception("批准待批准操作失败 id=%s", parked_id)
        return {"ok": False, "code": "error", "error": f"批准失败：{exc}"}


def reject_parked(
    parked_id: str, *, db_path: Path | None = None, now: float | None = None
) -> dict[str, Any]:
    """原子拒绝一条 pending 且未过期的待批准操作。"""
    path = Path(db_path) if db_path is not None else default_db_path()
    current = float(now if now is not None else time.time())
    try:
        ensure_schema(path)
        expire_pending(now=current, db_path=path)
        with _SCHEMA_LOCK, _connection(path) as connection:
            cursor = connection.execute(
                "UPDATE parked_actions SET status = ?, decided_at = ? "
                "WHERE id = ? AND status = ? AND expires_at > ?",
                (STATUS_REJECTED, current, str(parked_id), STATUS_PENDING, current),
            )
            updated = int(cursor.rowcount or 0) > 0
        if not updated:
            row = get_parked(parked_id, db_path=path)
            if row is None:
                return {"ok": False, "code": "not_found", "error": "待批准操作不存在"}
            if row["status"] == STATUS_EXPIRED or (
                row["status"] == STATUS_PENDING and row["expiresAt"] <= current
            ):
                return {"ok": False, "code": "expired", "error": "待批准操作已过期"}
            return {
                "ok": False,
                "code": "conflict",
                "error": f"待批准操作已处理（{row['status']}）",
            }
        return {
            "ok": True,
            "parked": get_parked(parked_id, db_path=path, public=True),
        }
    except Exception as exc:  # noqa: BLE001
        logger.exception("拒绝待批准操作失败 id=%s", parked_id)
        return {"ok": False, "code": "error", "error": f"拒绝失败：{exc}"}


__all__ = [
    "CRASH_RECOVERY_RESULT",
    "EXPIRY_DAYS",
    "PARKED_MESSAGE",
    "STATUS_APPROVED",
    "STATUS_EXECUTED",
    "STATUS_EXPIRED",
    "STATUS_FAILED",
    "STATUS_PENDING",
    "STATUS_REJECTED",
    "TRIGGER_GUARD",
    "TRIGGER_TIMEOUT",
    "approve_parked",
    "count_pending_readonly",
    "ensure_schema",
    "expire_pending",
    "get_parked",
    "list_parked",
    "park_action",
    "parked_result",
    "public_payload",
    "recover_on_startup",
    "reject_parked",
]
