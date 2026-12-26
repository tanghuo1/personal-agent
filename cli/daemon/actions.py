"""操作记录持久化（阶段 E · F11）：读写 ``events.db`` 的 ``actions`` 表。

表结构::

    actions(
        id TEXT PRIMARY KEY,
        ts REAL,
        session_id TEXT,
        turn_id TEXT,
        tool TEXT,
        capabilities TEXT,   -- JSON 数组字符串
        summary TEXT,        -- 一句话摘要（不存正文、不存密钥）
        target TEXT,         -- 目标（路径/收件人/命令等）
        approved_by TEXT,    -- 真实用户批准时为 "user"，否则为空
        result TEXT          -- "ok" / "error"
    )

写入由工具注册表在每次带能力标签的工具调用结束后触发（失败也写）；
所有文本都过一遍全局脱敏（``agent.logging_setup.redact_text``）。
记录保留 90 天，新写入时顺带清理过期行；支持一键清空。
"""
from __future__ import annotations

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

from agent.logging_setup import redact_text

from .schedule import default_db_path

logger = logging.getLogger(__name__)

ACTIONS_RETENTION_DAYS = 90
DEFAULT_ACTIONS_LIMIT = 500
MAX_ACTIONS_LIMIT = 2000
_MAX_SUMMARY = 240
_MAX_TARGET = 200

_SCHEMA_LOCK = threading.RLock()
_INITIALIZED: set[str] = set()

_SECRET_REF_RE = re.compile(r"secret://[^\s'\"`]+")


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


#: 后续版本补过的 actions 列（幂等迁移用；id 是主键，不参与补列）。
_ACTIONS_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("ts", "REAL"),
    ("session_id", "TEXT"),
    ("turn_id", "TEXT"),
    ("tool", "TEXT"),
    ("capabilities", "TEXT"),
    ("summary", "TEXT"),
    ("target", "TEXT"),
    ("approved_by", "TEXT"),
    ("result", "TEXT"),
)


def _inspect_actions_schema(path: Path) -> tuple[bool, list[tuple[str, str]]]:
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
        if "actions" not in app_tables:
            # 旧库（含其它表）缺 actions 表：新建表前先备份；空库不算迁移。
            return bool(app_tables), []
        columns = {
            str(row[1])
            for row in connection.execute("PRAGMA table_info(actions)").fetchall()
        }
        missing = [
            (name, ddl)
            for name, ddl in _ACTIONS_MIGRATION_COLUMNS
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
        logger.warning("操作记录表迁移前备份失败（已忽略）：%s", exc)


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
                needs_backup, missing_columns = _inspect_actions_schema(path)
            except sqlite3.Error:
                needs_backup, missing_columns = False, []
        if needs_backup:
            _backup_before_migration(path)
        with _connection(path) as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS actions (
                    id TEXT PRIMARY KEY,
                    ts REAL,
                    session_id TEXT,
                    turn_id TEXT,
                    tool TEXT,
                    capabilities TEXT,
                    summary TEXT,
                    target TEXT,
                    approved_by TEXT,
                    result TEXT
                );
                CREATE INDEX IF NOT EXISTS actions_ts_idx
                    ON actions(ts);
                CREATE INDEX IF NOT EXISTS actions_session_idx
                    ON actions(session_id, ts);
                """
            )
            for name, ddl in missing_columns:
                connection.execute(f"ALTER TABLE actions ADD COLUMN {name} {ddl}")
        _INITIALIZED.add(key)


def _redact(value: Any) -> str:
    """脱敏并截断：所有落库文本都经过这里。"""
    text = value if isinstance(value, str) else ("" if value is None else str(value))
    if not text:
        return ""
    text = redact_text(text)
    text = _SECRET_REF_RE.sub("***", text)
    return text


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    try:
        raw_caps = json.loads(row["capabilities"] or "[]")
    except (TypeError, ValueError):
        raw_caps = []
    capabilities = [str(item) for item in raw_caps] if isinstance(raw_caps, list) else []
    return {
        "id": str(row["id"]),
        "ts": float(row["ts"] or 0.0),
        "session_id": (
            str(row["session_id"]) if row["session_id"] is not None else None
        ),
        "turn_id": str(row["turn_id"]) if row["turn_id"] is not None else None,
        "tool": str(row["tool"] or ""),
        "capabilities": capabilities,
        "summary": str(row["summary"] or ""),
        "target": str(row["target"] or ""),
        "approved_by": str(row["approved_by"] or ""),
        "result": str(row["result"] or ""),
    }


def _param_text(params: dict[str, Any], key: str) -> str:
    value = params.get(key)
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item) for item in value if item is not None)
    if isinstance(value, dict):
        return ""
    return str(value)


def _first_param(params: dict[str, Any], *keys: str) -> str:
    for key in keys:
        text = _param_text(params, key).strip()
        if text:
            return text
    return ""


def _line_count(content: Any) -> int:
    if not isinstance(content, str) or not content:
        return 0
    return len(content.splitlines())


def _safe_target(tool: str, params: dict[str, Any]) -> str:
    """提取目标：只取白名单字段，绝不碰正文/密码/填表值。"""
    if tool == "mail_send":
        return _param_text(params, "to")
    if tool in {"browser_fill", "browser_click"}:
        return _first_param(params, "selector", "text")
    keys = (
        "path",
        "filename",
        "to",
        "id",
        "url",
        "command",
        "query",
        "selector",
        "cron",
        "title",
        "name",
    )
    return _first_param(params, *keys)


def build_action_summary(
    tool: str,
    params: dict[str, Any],
    result: dict[str, Any] | None,
    capabilities: list[str] | tuple[str, ...] = (),
) -> tuple[str, str]:
    """生成一句话摘要与目标；不包含正文、密码等敏感内容。"""
    values = params if isinstance(params, dict) else {}
    data = result.get("data") if isinstance(result, dict) else None
    data = data if isinstance(data, dict) else {}
    target = _safe_target(tool, values)
    caps = set(capabilities or ())

    if tool == "write_file":
        path = _param_text(values, "path").strip() or str(
            data.get("relativePath") or ""
        )
        verb = "覆盖" if data.get("overwritten") else "写入"
        lines = _line_count(values.get("content"))
        summary = f"{verb} {path}（+{lines} 行）" if path else f"{verb}文件（+{lines} 行）"
        return summary, path or target
    if tool == "edit_file":
        path = _param_text(values, "path").strip()
        return (f"编辑 {path}" if path else "编辑文件"), path or target
    if tool in {"apply_patch", "propose_patch"}:
        patch = _param_text(values, "patch")
        files = [
            line[4:].strip()
            for line in patch.splitlines()
            if line.startswith("+++ ") or line.startswith("--- ")
        ]
        label = target or (files[0].replace("b/", "", 1) if files else "")
        return (f"应用补丁：{label}" if label else "应用补丁"), label
    if tool == "run_shell":
        command = _param_text(values, "command").strip()
        return (f"执行命令：{command}" if command else "执行命令"), command
    if tool in ("mail_send", "mail_draft"):
        recipients = _param_text(values, "to").strip()
        subject = _param_text(values, "subject").strip()
        verb = "起草邮件给" if tool == "mail_draft" else "发送邮件给"
        summary = f"{verb} {recipients}：主题 {subject}" if subject else f"{verb} {recipients}"
        return summary.strip(), recipients
    if tool == "calendar_add":
        title = _first_param(values, "title", "summary", "name")
        return (f"添加日程：{title}" if title else "添加日程"), title
    if tool == "calendar_remove":
        event_id = _param_text(values, "id").strip()
        return (f"删除日程：{event_id}" if event_id else "删除日程"), event_id
    if tool == "schedule_create":
        label = _first_param(values, "name", "prompt")
        cron = _param_text(values, "cron").strip()
        summary = f"创建定时任务：{label}" + (f"（{cron}）" if cron else "")
        return summary if label or cron else "创建定时任务", label or cron
    if tool == "schedule_delete":
        schedule_id = _param_text(values, "id").strip()
        return (f"删除定时任务：{schedule_id}" if schedule_id else "删除定时任务"), schedule_id
    if tool == "browser_click":
        selector = _first_param(values, "selector", "text")
        return (f"点击网页：{selector}" if selector else "点击网页"), selector
    if tool == "browser_fill":
        selector = _param_text(values, "selector").strip()
        return (f"填写网页：{selector}" if selector else "填写网页"), selector
    if tool == "download_url":
        url = _param_text(values, "url").strip()
        filename = _param_text(values, "filename").strip()
        label = filename or url
        return (f"下载文件：{label}" if label else "下载文件"), label
    if tool == "read_text_file":
        path = _param_text(values, "path").strip()
        return (f"读取 {path}" if path else "读取文件"), path
    if "delete" in caps:
        label = target or tool
        return f"删除：{label}", target
    if target:
        return f"调用 {tool}：{target}", target
    return f"调用 {tool}", ""


def purge_expired(
    days: int = ACTIONS_RETENTION_DAYS,
    *,
    now: float | None = None,
    db_path: Path | None = None,
) -> int:
    """删除超过保留期的操作记录，返回删除行数。"""
    cutoff = float(now if now is not None else time.time()) - max(0, int(days)) * 86400
    path = Path(db_path) if db_path is not None else default_db_path()
    try:
        _ensure_schema(path)
        with _connection(path) as connection:
            cursor = connection.execute("DELETE FROM actions WHERE ts < ?", (cutoff,))
            return int(cursor.rowcount or 0)
    except Exception as exc:  # noqa: BLE001 - 清理失败不影响主流程
        logger.warning("清理过期操作记录失败：%s", exc)
        return 0


def record_action(
    tool: str,
    params: Any = None,
    result: Any = None,
    capabilities: Any = None,
    *,
    summary: str | None = None,
    target: str | None = None,
    session_id: str | None = None,
    turn_id: str | None = None,
    approved_by: str = "",
    result_status: str | None = None,
    db_path: Path | None = None,
    ts: float | None = None,
) -> dict[str, Any] | None:
    """写入一行操作记录（顺带清理 90 天前的旧行）；失败只记日志不抛错。

    ``result_status`` 可显式覆盖 result（例如延迟发信的 ``pending``、
    撤回后的 ``cancelled``）；省略时仍为 ``ok`` / ``error``。
    """
    try:
        path = Path(db_path) if db_path is not None else default_db_path()
        _ensure_schema(path)
        values = params if isinstance(params, dict) else {}
        caps = sorted(str(item) for item in (capabilities or ()))
        result_dict = result if isinstance(result, dict) else {"ok": False}
        if summary is None or target is None:
            computed_summary, computed_target = build_action_summary(
                str(tool), values, result_dict, caps
            )
            summary = computed_summary if summary is None else summary
            target = computed_target if target is None else target
        ok = bool(result_dict.get("ok"))
        status = (
            str(result_status).strip()
            if isinstance(result_status, str) and result_status.strip()
            else ("ok" if ok else "error")
        )
        record = {
            "id": uuid.uuid4().hex,
            "ts": float(ts if ts is not None else time.time()),
            "session_id": session_id,
            "turn_id": turn_id,
            "tool": str(tool),
            "capabilities": caps,
            "summary": _redact(summary)[:_MAX_SUMMARY],
            "target": _redact(target)[:_MAX_TARGET],
            "approved_by": _redact(approved_by),
            "result": status,
        }
        cutoff = record["ts"] - ACTIONS_RETENTION_DAYS * 86400
        with _connection(path) as connection:
            connection.execute("DELETE FROM actions WHERE ts < ?", (cutoff,))
            connection.execute(
                """
                INSERT INTO actions(
                    id, ts, session_id, turn_id, tool, capabilities,
                    summary, target, approved_by, result
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["id"],
                    record["ts"],
                    record["session_id"],
                    record["turn_id"],
                    record["tool"],
                    json.dumps(record["capabilities"], ensure_ascii=False),
                    record["summary"],
                    record["target"],
                    record["approved_by"],
                    record["result"],
                ),
            )
        return record
    except Exception as exc:  # noqa: BLE001 - 记录失败绝不打断工具执行
        logger.warning("写入操作记录失败 tool=%s：%s", tool, exc)
        return None


def list_actions(
    *,
    since: float | None = None,
    capability: str | None = None,
    session_id: str | None = None,
    limit: int = DEFAULT_ACTIONS_LIMIT,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """按时间倒序列出操作记录，可按 since / 能力标签 / 会话筛选。"""
    path = Path(db_path) if db_path is not None else default_db_path()
    try:
        _ensure_schema(path)
        clauses: list[str] = []
        params: list[Any] = []
        if since is not None:
            clauses.append("ts >= ?")
            params.append(float(since))
        if session_id:
            clauses.append("session_id = ?")
            params.append(str(session_id))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        cap = str(capability).strip() if capability else ""
        try:
            lim = max(1, min(int(limit), MAX_ACTIONS_LIMIT))
        except (TypeError, ValueError):
            lim = DEFAULT_ACTIONS_LIMIT
        with _connection(path) as connection:
            rows = connection.execute(
                f"SELECT * FROM actions{where} ORDER BY ts DESC, id DESC",
                params,
            ).fetchall()
        result: list[dict[str, Any]] = []
        for raw in rows:
            item = _row(raw)
            if item is None:
                continue
            if cap and cap not in item["capabilities"]:
                continue
            result.append(item)
            if len(result) >= lim:
                break
        return result
    except Exception as exc:  # noqa: BLE001 - 读取失败返回空列表
        logger.warning("读取操作记录失败：%s", exc)
        return []


def set_action_result(
    action_id: str,
    result: str,
    *,
    db_path: Path | None = None,
) -> bool:
    """更新一条操作记录的 result（如 queued -> ok / cancelled / error）。

    返回是否确实更新了一行；失败只记日志并返回 False。
    """
    if not isinstance(action_id, str) or not action_id.strip():
        return False
    path = Path(db_path) if db_path is not None else default_db_path()
    try:
        _ensure_schema(path)
        with _connection(path) as connection:
            cursor = connection.execute(
                "UPDATE actions SET result = ? WHERE id = ?",
                (str(result or ""), action_id),
            )
            return int(cursor.rowcount or 0) > 0
    except Exception as exc:  # noqa: BLE001 - 更新失败只记日志
        logger.warning("更新操作记录结果失败 id=%s：%s", action_id, exc)
        return False


def clear_actions(db_path: Path | None = None) -> int:
    """清空全部操作记录，返回删除行数。"""
    path = Path(db_path) if db_path is not None else default_db_path()
    try:
        _ensure_schema(path)
        with _connection(path) as connection:
            cursor = connection.execute("DELETE FROM actions")
            return int(cursor.rowcount or 0)
    except Exception as exc:  # noqa: BLE001 - 清空失败返回 0
        logger.warning("清空操作记录失败：%s", exc)
        return 0


__all__ = [
    "ACTIONS_RETENTION_DAYS",
    "build_action_summary",
    "clear_actions",
    "list_actions",
    "purge_expired",
    "record_action",
    "set_action_result",
]
