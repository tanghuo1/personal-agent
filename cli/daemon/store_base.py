"""SQLite persistence for daemon sessions, turns, events, and approvals."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from collections.abc import Sequence
from contextlib import contextmanager
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from agent.config import get_settings
from agent.memory.history import read_history

from . import protocol

logger = logging.getLogger(__name__)

#: 当前数据库结构的版本号，记录在 ``PRAGMA user_version`` 里。
#: v1 = 现行结构（sessions/turns/events/approvals/session_checkpoints 全量列）。
SCHEMA_VERSION = 1


class SchemaMigrationError(RuntimeError):
    """A schema migration step failed; ``step`` names the failing step."""

    def __init__(self, step: str, cause: BaseException) -> None:
        self.step = step
        self.cause = cause
        super().__init__(f"schema migration step {step!r} failed: {cause}")


#: 列迁移步骤：``(步骤名, 表, 列, 列定义)``。表名/列名都来自本模块常量，
#: 不接触用户输入；步骤名用于 ERROR 日志与降级警告里的「失败步骤」。
_MIGRATION_STEPS: tuple[tuple[str, str, str, str], ...] = (
    ("sessions.title", "sessions", "title", "TEXT"),
    # P0-2：上一轮预算耗尽时的断点进度（JSON），供用户说「继续」时续做。
    ("sessions.pending", "sessions", "pending", "TEXT"),
    ("sessions.archived", "sessions", "archived", "INTEGER NOT NULL DEFAULT 0"),
    # B06：工具预算记录。旧库的 turns 表没有这三列，升级时补齐；
    # ``tool_budget`` 允许为空（旧轮次不知道当时的配置上限）。
    ("turns.tool_calls", "turns", "tool_calls", "INTEGER NOT NULL DEFAULT 0"),
    ("turns.tool_budget", "turns", "tool_budget", "INTEGER"),
    ("turns.budget_exhausted", "turns", "budget_exhausted", "INTEGER NOT NULL DEFAULT 0"),
    # B07：requestId 请求指纹。旧库/旧回合没有指纹（NULL），只能按
    # requestId 幂等匹配，不能判断负载是否变化；见 runtime 的冲突检查。
    ("turns.request_fingerprint", "turns", "request_fingerprint", "TEXT"),
    # B08：checkpoint 同时快照每会话的模型历史（history.json）。
    # 旧库的 checkpoint 没有快照，迁移后为 NULL（无法回滚历史），
    # restore 会以 historyRestored=False + warning 明确告知。
    ("session_checkpoints.history", "session_checkpoints", "history", "TEXT"),
)


def _add_column_if_missing(
    connection: sqlite3.Connection, table: str, column: str, ddl: str
) -> None:
    """Add one column if the table lacks it (idempotent migration primitive)."""
    columns = {
        row["name"]
        for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
    }
    if column not in columns:
        connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


class SessionNotFoundError(KeyError):
    """Raised when a turn references a session that has not been created."""


class HistoryRestoreError(RuntimeError):
    """Raised when a checkpoint's history snapshot cannot be written back.

    The SQLite rewind is rolled back before this propagates, so callers must
    not report the restore as successful.
    """


#: Error written on turns that were still running when the daemon died.
RECOVERY_ERROR_MESSAGE = "daemon restarted before this turn finished"

#: Terminal status for a turn that used up ``TOOL_CALL_LIMIT`` while the model
#: still wanted tools. It is neither a success nor a failure: the user can ask
#: again (with a larger budget or a narrower task); nothing is replayed.
STATUS_PAUSED_BUDGET = "paused_budget"

#: Terminal status for a turn that was still ``running`` when the daemon
#: stopped. The worker may or may not have executed side effects before it
#: died, so the outcome is unknown; it must not be replayed automatically.
STATUS_OUTCOME_UNKNOWN = "outcome_unknown"

#: F7：未返回的高危工具调用在断点里的固定提示。
UNCERTAIN_STEP_NOTE = "该步结果未知，继续前先核实"

#: F7：这些能力标签的未返回调用在续做时必须重新审批。
_RECOVERY_REAPPROVAL_CAPABILITIES = frozenset(
    {"execute", "send_external", "delete", "persist"}
)

#: F7：恢复轮次时没有任何未返回工具调用的兜底 blockedAt。
_UNKNOWN_RECOVERY_STEP = "上一轮未完成的步骤"


def _write_bytes_atomic(path: Path, payload: bytes) -> None:
    """Atomically replace ``path`` with ``payload``.

    Unlike ``agent.memory.paths.write_json_atomic`` this does not swallow
    errors: checkpoint restore must be able to roll the SQLite transaction
    back and report failure when the history file cannot be written.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f"{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _write_history_atomic(path: Path, text: str) -> None:
    """Write a checkpoint's history snapshot as JSONL atomically.

    Checkpoints keep their history as a JSON array string (upper-layer
    compatibility), while the on-disk ``history.json`` is JSONL. Corrupt or
    non-array snapshots fall back to an empty file, matching the old
    ``restore`` behaviour of not inventing history.
    """
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = []
    entries = parsed if isinstance(parsed, list) else []
    payload = "".join(
        json.dumps(item, ensure_ascii=False) + "\n"
        for item in entries
        if isinstance(item, dict)
    )
    _write_bytes_atomic(path, payload.encode("utf-8"))


def _restore_history_file(path: Path, previous: bytes | None) -> None:
    """Best-effort rollback of a history write after a failed DB commit."""
    try:
        if previous is None:
            path.unlink(missing_ok=True)
        else:
            _write_bytes_atomic(path, previous)
    except OSError:
        pass



def _session_dict(row: sqlite3.Row) -> dict[str, Any]:
    result = dict(row)
    result["sessionId"] = result["id"]
    result["archived"] = bool(result.get("archived"))
    return result


def _session_summary(row: sqlite3.Row) -> dict[str, Any]:
    """Protocol-shaped session summary (camelCase keys, as the UI expects)."""
    return {
        "id": row["id"],
        "model": row["model"],
        "permissionMode": row["permission_mode"],
        "mode": row["mode"],
        "title": row["title"],
        "archived": bool(row["archived"]),
        "stateVersion": int(row["state_version"]),
        "updatedAt": float(row["updated_at"]),
    }


def _turn_dict(row: sqlite3.Row) -> dict[str, Any]:
    result = dict(row)
    result.update(id=result["id"], turnId=result["id"], sessionId=result["session_id"],
                  requestId=result["request_id"],
                  requestFingerprint=result.get("request_fingerprint"))
    # B06：turns 同时是 run 记录，补齐 JSON 友好的预算字段。
    result["toolCalls"] = int(result.get("tool_calls") or 0)
    budget = result.get("tool_budget")
    result["toolBudget"] = int(budget) if budget is not None else None
    result["budgetExhausted"] = bool(result.get("budget_exhausted"))
    return result


def _approval_dict(row: sqlite3.Row) -> dict[str, Any]:
    result = dict(row)
    result["params"] = json.loads(result["params"])
    result["denial"] = json.loads(result["denial"])
    result.update(approvalId=result["id"], sessionId=result["session_id"],
                  turnId=result["turn_id"])
    return result


def _checkpoint_dict(row: sqlite3.Row) -> dict[str, Any]:
    """Protocol-shaped checkpoint (camelCase keys, as the UI expects).

    The history body is deliberately not exposed: list responses only report
    whether a snapshot exists.
    """
    return {
        "id": row["id"],
        "label": row["label"],
        "lastSeq": int(row["last_seq"]),
        "stateVersion": int(row["state_version"]),
        "createdAt": float(row["created_at"]),
        "hasHistory": row["history"] is not None,
    }
