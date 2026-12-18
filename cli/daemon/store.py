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


class Store:
    """Small thread-safe SQLite store; each operation uses a fresh connection."""

    def __init__(self, data_dir: str | Path | None = None) -> None:
        base = Path(data_dir) if data_dir is not None else get_settings().data_dir
        self.data_dir = base
        daemon_dir = base / "daemon"
        daemon_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = daemon_dir / "events.db"
        self._write_lock = threading.RLock()
        self._clock_lock = threading.Lock()
        self._last_stamp = 0.0
        #: 迁移失败时不抛异常：daemon 以此字段向 /api/health 暴露可见警告。
        self.migration_warning: str | None = None
        #: F7：最近一次恢复 running 轮次时生成的断点（供 daemon 发通知）。
        self.recovered_checkpoints: list[dict[str, Any]] = []
        self.create_schema()

    def _now(self) -> float:
        """Strictly increasing wall-clock stamp.

        Windows' ``time.time()`` has ~15 ms resolution, so two sessions
        touched inside the same tick would tie and make "newest first"
        ordering arbitrary. Nudging the value forward keeps the order total.
        """
        with self._clock_lock:
            stamp = time.time()
            if stamp <= self._last_stamp:
                stamp = self._last_stamp + 1e-6
            self._last_stamp = stamp
            return stamp

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=30.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 30000")
        return connection

    @contextmanager
    def _connection(self):
        connection = self._connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def create_schema(self) -> None:
        """Create the schema and migrate an existing database to v1.

        - 新库：``executescript`` 一次建到当前结构，随后直接写
          ``PRAGMA user_version = SCHEMA_VERSION``。
        - 旧库（``user_version = 0``）：先补建缺失的表，再逐列执行带
          ``PRAGMA table_info`` 守卫的迁移步骤；全部成功后写版本号。
          版本号已是最新的库也会跑一遍守卫检查（自愈被外部删掉的列），
          守卫保证不会重复加列、不会重建已有表。
        - 迁移失败：记 ERROR 日志（含失败步骤），``migration_warning``
          置为可读提示，daemon 仍继续启动（不静默、不阻塞）。
        """
        try:
            with self._write_lock, self._connection() as connection:
                self._apply_schema(connection)
        except SchemaMigrationError as exc:
            logger.error(
                "数据库 schema 迁移失败（步骤：%s）：%s",
                exc.step,
                exc.cause,
                exc_info=True,
            )
            self.migration_warning = (
                f"数据库迁移失败（步骤：{exc.step}），数据可能需要修复；"
                "本次启动已降级运行，请检查日志并备份后处理。"
            )
        except Exception as exc:  # noqa: BLE001 - 建表失败也不能阻止 daemon 启动
            logger.error("数据库 schema 初始化失败：%s", exc, exc_info=True)
            self.migration_warning = (
                f"数据库初始化失败（{exc}），数据可能需要修复；"
                "本次启动已降级运行，请检查日志并备份后处理。"
            )

    def _apply_schema(self, connection: sqlite3.Connection) -> None:
        """建表与迁移的实际执行体（异常由 :meth:`create_schema` 统一收口）。"""
        connection.execute("PRAGMA journal_mode = WAL")
        had_tables = self._has_any_app_table(connection)
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                model TEXT,
                permission_mode TEXT,
                mode TEXT NOT NULL DEFAULT 'normal',
                title TEXT,
                archived INTEGER NOT NULL DEFAULT 0,
                state_version INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL DEFAULT (0),
                updated_at REAL NOT NULL DEFAULT (0),
                pending TEXT
            );
            CREATE TABLE IF NOT EXISTS turns (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                request_id TEXT NOT NULL,
                request_fingerprint TEXT,
                status TEXT NOT NULL DEFAULT 'running',
                prompt TEXT NOT NULL,
                reply TEXT,
                error TEXT,
                started_at REAL NOT NULL DEFAULT (0),
                finished_at REAL,
                tool_calls INTEGER NOT NULL DEFAULT 0,
                tool_budget INTEGER,
                budget_exhausted INTEGER NOT NULL DEFAULT 0,
                UNIQUE(session_id, request_id),
                FOREIGN KEY(session_id) REFERENCES sessions(id)
            );
            CREATE INDEX IF NOT EXISTS turns_session_idx
                ON turns(session_id, started_at);
            CREATE TABLE IF NOT EXISTS events (
                session_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                turn_id TEXT NOT NULL,
                name TEXT NOT NULL,
                ts REAL NOT NULL,
                data TEXT NOT NULL,
                PRIMARY KEY(session_id, seq),
                FOREIGN KEY(session_id) REFERENCES sessions(id)
            );
            CREATE TABLE IF NOT EXISTS approvals (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                turn_id TEXT,
                tool TEXT NOT NULL,
                params TEXT NOT NULL DEFAULT '{}',
                denial TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'pending',
                decision TEXT,
                created_at REAL NOT NULL DEFAULT (0),
                resolved_at REAL,
                FOREIGN KEY(session_id) REFERENCES sessions(id)
            );
            CREATE INDEX IF NOT EXISTS approvals_session_idx
                ON approvals(session_id, status);
            CREATE TABLE IF NOT EXISTS session_checkpoints (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                label TEXT NOT NULL DEFAULT '',
                last_seq INTEGER NOT NULL,
                state_version INTEGER NOT NULL,
                config TEXT NOT NULL DEFAULT '{}',
                history TEXT,
                created_at REAL NOT NULL,
                FOREIGN KEY(session_id) REFERENCES sessions(id)
            );
            CREATE INDEX IF NOT EXISTS session_checkpoints_session_idx
                ON session_checkpoints(session_id, created_at);
            CREATE TABLE IF NOT EXISTS notifications (
                id TEXT PRIMARY KEY,
                created_at REAL,
                title TEXT,
                body TEXT,
                source TEXT,
                session_id TEXT,
                read INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS notifications_unread_idx
                ON notifications(read, created_at);
            CREATE TABLE IF NOT EXISTS contacts (
                name TEXT,
                email TEXT UNIQUE,
                last_contacted REAL,
                count INTEGER
            );
            CREATE TABLE IF NOT EXISTS followup_reminders (
                item_key TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                last_notified REAL NOT NULL
            );
            """
        )
        if had_tables:
            current = self._user_version(connection)
            if current > SCHEMA_VERSION:
                # 数据库来自更新版本的 daemon：不降级、不改写版本号。
                logger.warning(
                    "数据库 schema 版本 %d 高于当前支持的 %d，跳过迁移",
                    current,
                    SCHEMA_VERSION,
                )
                return
            # 迁移步骤自带列守卫：旧库（含版本号仍是 0 的库）补齐缺列；
            # 即使版本号已是最新，也做一次自愈式检查（例如列被外部工具
            # 删掉时会被补回），守卫保证不会重复加列。
            self._migrate_schema(connection)
        self._set_user_version(connection, SCHEMA_VERSION)

    @staticmethod
    def _has_any_app_table(connection: sqlite3.Connection) -> bool:
        """库里是否已有本模块的表（用于区分「新库」与「旧库」）。"""
        row = connection.execute(
            """
            SELECT 1 FROM sqlite_master
            WHERE type = 'table'
              AND name IN ('sessions', 'turns', 'events', 'approvals',
                           'session_checkpoints')
            LIMIT 1
            """
        ).fetchone()
        return row is not None

    @staticmethod
    def _user_version(connection: sqlite3.Connection) -> int:
        row = connection.execute("PRAGMA user_version").fetchone()
        return int(row[0]) if row is not None else 0

    @staticmethod
    def _set_user_version(connection: sqlite3.Connection, version: int) -> None:
        # PRAGMA 不支持参数绑定；版本号是本模块的整数常量。
        connection.execute(f"PRAGMA user_version = {int(version)}")

    @staticmethod
    def _migrate_schema(connection: sqlite3.Connection) -> None:
        """Add columns introduced after the first release, idempotently.

        ``CREATE TABLE IF NOT EXISTS`` never touches an existing table, so a
        database created by an older build keeps its old shape. Every column
        added later is listed in :data:`_MIGRATION_STEPS` with
        ``ALTER TABLE`` guarded by a ``PRAGMA table_info`` check, which makes
        the migration safe to run on every start. The failing step is carried
        by :class:`SchemaMigrationError` so the caller can log it.
        """
        for step, table, column, ddl in _MIGRATION_STEPS:
            try:
                _add_column_if_missing(connection, table, column, ddl)
            except Exception as exc:  # noqa: BLE001 - 转成带步骤名的迁移错误
                raise SchemaMigrationError(step, exc) from exc

    def upsert_session(
        self,
        session_id: str,
        *,
        model: str | None = None,
        permission_mode: str | None = None,
        mode: str = "normal",
        title: str | None = None,
        archived: bool | None = None,
    ) -> dict[str, Any]:
        """Create or refresh a session row.

        ``title`` and ``archived`` are only written when given: the runtime
        upserts a session on every turn and must not wipe the title or the
        archived flag the user set.
        """
        stamp = self._now()
        columns = ["id", "model", "permission_mode", "mode", "created_at", "updated_at"]
        values: list[Any] = [session_id, model, permission_mode, mode, stamp, stamp]
        updates = [
            "model = excluded.model",
            "permission_mode = excluded.permission_mode",
            "mode = excluded.mode",
            "state_version = sessions.state_version + 1",
            "updated_at = excluded.updated_at",
        ]
        if title is not None:
            columns.append("title")
            values.append(title)
            updates.append("title = excluded.title")
        if archived is not None:
            columns.append("archived")
            values.append(1 if archived else 0)
            updates.append("archived = excluded.archived")
        placeholders = ", ".join("?" for _ in columns)
        with self._write_lock, self._connection() as connection:
            connection.execute(
                f"""
                INSERT INTO sessions({', '.join(columns)})
                VALUES ({placeholders})
                ON CONFLICT(id) DO UPDATE SET
                    {', '.join(updates)}
                """,
                values,
            )
            row = connection.execute(
                "SELECT * FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
        assert row is not None
        return _session_dict(row)

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
        return _session_dict(row) if row is not None else None

    def set_session_pending(self, session_id: str, pending: dict[str, Any] | None) -> None:
        """记录或清除某会话的断点进度（P0-2）。

        预算耗尽时写入；正常完成时清除，error / aborted 则保留最后一次
        已知断点，供用户说「继续」时接着做。存 JSON 文本，便于跨进程/
        重启后仍能续做。
        """
        payload = None if pending is None else json.dumps(pending, ensure_ascii=False)
        with self._write_lock, self._connection() as connection:
            connection.execute(
                "UPDATE sessions SET pending = ? WHERE id = ?", (payload, session_id)
            )

    def get_session_pending(self, session_id: str) -> dict[str, Any] | None:
        """读取某会话的断点进度；没有或结构损坏时返回 None。"""
        with self._connection() as connection:
            row = connection.execute(
                "SELECT pending FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
        if row is None:
            return None
        raw = row["pending"]
        if not raw:
            return None
        try:
            value = json.loads(raw)
        except (ValueError, TypeError):
            return None
        return value if isinstance(value, dict) else None

    def update_session_config(
        self,
        session_id: str,
        *,
        model: Any = None,
        permission_mode: Any = None,
        mode: Any = None,
        title: Any = None,
        archived: Any = None,
        model_set: bool = False,
        permission_set: bool = False,
        mode_set: bool = False,
        title_set: bool = False,
        archived_set: bool = False,
    ) -> dict[str, Any] | None:
        """Update only the provided session fields; None when unknown.

        ``*_set`` distinguishes "not provided" from an explicit value so callers
        can patch one field without clearing the others.
        """
        fields: list[str] = []
        values: list[Any] = []
        if model_set:
            fields.append("model = ?")
            values.append(model)
        if permission_set:
            fields.append("permission_mode = ?")
            values.append(permission_mode)
        if mode_set:
            fields.append("mode = ?")
            values.append(mode)
        if title_set:
            fields.append("title = ?")
            values.append(title)
        if archived_set:
            fields.append("archived = ?")
            values.append(1 if archived else 0)
        if not fields:
            return self.session_summary(session_id)
        fields.append("updated_at = ?")
        values.append(self._now())
        values.append(session_id)
        with self._write_lock, self._connection() as connection:
            cursor = connection.execute(
                f"UPDATE sessions SET {', '.join(fields)} WHERE id = ?", values
            )
            if cursor.rowcount == 0:
                return None
        return self.session_summary(session_id)

    def list_sessions(self, include_archived: bool = False) -> list[dict[str, Any]]:
        """All sessions, newest update first.

        Archived sessions are hidden unless ``include_archived`` is set: the
        default list is the user's working set.
        """
        query = "SELECT * FROM sessions"
        if not include_archived:
            query += " WHERE archived = 0"
        query += " ORDER BY updated_at DESC, id"
        with self._connection() as connection:
            rows = connection.execute(query).fetchall()
        return [_session_dict(row) for row in rows]

    def delete_session(self, session_id: str) -> bool:
        """Delete a session and everything that belongs to it.

        The child rows go first so the delete works even on a database whose
        foreign keys were never enforced, and so a partially deleted session
        never leaves orphaned turns behind. Returns ``False`` when the session
        does not exist.
        """
        with self._write_lock, self._connection() as connection:
            row = connection.execute(
                "SELECT 1 FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
            if row is None:
                return False
            connection.execute("DELETE FROM events WHERE session_id = ?", (session_id,))
            connection.execute("DELETE FROM approvals WHERE session_id = ?", (session_id,))
            connection.execute("DELETE FROM turns WHERE session_id = ?", (session_id,))
            connection.execute(
                "DELETE FROM session_checkpoints WHERE session_id = ?", (session_id,)
            )
            connection.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        return True

    def append_event(self, session_id: str, event: dict[str, Any]) -> dict[str, Any]:
        """Persist an event and bump the session row in one transaction.

        The store owns the per-session sequence: the next ``seq`` is read and
        the row is written under the same ``BEGIN IMMEDIATE`` write lock, so
        two daemons over one database file can never hand out the same
        sequence number. The assigned ``seq`` is written back into
        ``event``, so the caller broadcasts the number that was stored.

        The session ``updated_at`` must follow the event stream: a session
        that is being written to is the session the user is looking at, so
        the session list has to reorder instead of showing a stale order.

        A ``session.updated`` event carries the session summary. The summary
        is read *after* the row was bumped, so the published
        ``stateVersion``/``updatedAt`` are the values the session really
        carries once the event is stored. Returns that summary (empty when
        the session is unknown).
        """
        with self._write_lock, self._connection() as connection:
            # BEGIN IMMEDIATE takes the database write lock right away: the
            # sequence is read and the row is written under the same lock.
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE sessions SET updated_at = ?, state_version = state_version + 1
                WHERE id = ?
                """,
                (self._now(), session_id),
            )
            summary: dict[str, Any] = {}
            if event.get("name") == protocol.EVENT_SESSION_UPDATED:
                row = connection.execute(
                    "SELECT * FROM sessions WHERE id = ?", (session_id,)
                ).fetchone()
                summary = _session_summary(row) if row is not None else {}
                data = dict(event.get("data") or {})
                data.update(summary)
                event["data"] = data
            data = event.get("data", {})
            payload = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
            # One statement allocates the next sequence number and writes
            # the row: SQLite runs it under the write lock taken above, so
            # the number can never be handed out twice.
            row = connection.execute(
                """
                INSERT INTO events(session_id, seq, turn_id, name, ts, data)
                SELECT ?, COALESCE(MAX(seq), 0) + 1, ?, ?, ?, ?
                FROM events WHERE session_id = ?
                RETURNING seq
                """,
                (
                    session_id,
                    str(event["turnId"]),
                    str(event["name"]),
                    float(event["ts"]),
                    payload,
                    session_id,
                ),
            ).fetchone()
            event["seq"] = int(row["seq"]) if row is not None else 1
        return summary

    def session_summary(self, session_id: str) -> dict[str, Any] | None:
        """Protocol-shaped summary of one session (``None`` when unknown)."""
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
        return _session_summary(row) if row is not None else None

    def list_events(
        self,
        session_id: str,
        after_seq: int = 0,
        *,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """List stored events after ``after_seq`` in ascending seq order.

        ``limit`` is an optional cap. When given, the newest ``limit`` events
        (largest seq) after ``after_seq`` are selected but still returned in
        ascending order, so a bounded snapshot keeps the tail of the stream
        instead of its oldest rows. ``limit=None`` keeps the legacy unbounded
        behaviour.
        """
        if limit is None:
            query = """
                SELECT seq, turn_id, name, ts, data FROM events
                WHERE session_id = ? AND seq > ? ORDER BY seq
            """
            params: tuple[Any, ...] = (session_id, int(after_seq))
        else:
            query = """
                SELECT seq, turn_id, name, ts, data FROM (
                    SELECT seq, turn_id, name, ts, data FROM events
                    WHERE session_id = ? AND seq > ? ORDER BY seq DESC LIMIT ?
                ) ORDER BY seq
            """
            params = (session_id, int(after_seq), max(0, int(limit)))
        with self._connection() as connection:
            rows = connection.execute(query, params).fetchall()
        return [
            {
                "type": "event",
                "seq": row["seq"],
                "turnId": row["turn_id"],
                "sessionId": session_id,
                "name": row["name"],
                "ts": row["ts"],
                "data": json.loads(row["data"]),
            }
            for row in rows
        ]

    def list_session_page(
        self,
        session_id: str,
        *,
        limit: int = 50,
        before_seq: int | None = None,
    ) -> dict[str, Any]:
        """One page of the newest turns (and their events) for a session.

        ``limit`` counts turns, not events: the page holds the newest
        ``limit`` turn groups (each identified by ``turn_id``), ordered by the
        turn's last event seq. ``before_seq`` keeps only events strictly older
        than that seq, so callers can walk backwards one page at a time.
        Events are returned in ascending seq order and turns newest-first.

        Returns a plain dict so the HTTP layer can shape the response; the
        query never loads the whole event log into memory when only the tail
        is requested.
        """
        page_limit = max(1, int(limit))
        cutoff = None if before_seq is None else max(0, int(before_seq))
        with self._connection() as connection:
            row = connection.execute(
                "SELECT COALESCE(MAX(seq), 0) AS seq FROM events WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            last_seq = int(row["seq"]) if row is not None else 0

            group_query = (
                "SELECT turn_id, MIN(seq) AS min_seq, MAX(seq) AS max_seq "
                "FROM events WHERE session_id = ?"
            )
            group_params: list[Any] = [session_id]
            if cutoff is not None:
                group_query += " AND seq < ?"
                group_params.append(cutoff)
            group_query += " GROUP BY turn_id ORDER BY max_seq DESC LIMIT ?"
            group_params.append(page_limit)
            groups = connection.execute(group_query, group_params).fetchall()
            if not groups:
                return {
                    "events": [],
                    "turns": [],
                    "lastSeq": last_seq,
                    "oldestSeq": None,
                    "newestSeq": None,
                    "hasMore": False,
                }

            turn_ids = [str(item["turn_id"]) for item in groups]
            placeholders = ",".join("?" for _ in turn_ids)
            low_seq = min(int(item["min_seq"]) for item in groups)
            high_seq = max(int(item["max_seq"]) for item in groups)
            event_rows = connection.execute(
                f"""
                SELECT seq, turn_id, name, ts, data FROM events
                WHERE session_id = ? AND seq >= ? AND seq <= ?
                  AND turn_id IN ({placeholders})
                ORDER BY seq
                """,
                [session_id, low_seq, high_seq, *turn_ids],
            ).fetchall()
            more_row = connection.execute(
                "SELECT 1 FROM events WHERE session_id = ? AND seq < ? LIMIT 1",
                (session_id, low_seq),
            ).fetchone()
            turn_rows = connection.execute(
                f"""
                SELECT * FROM turns
                WHERE session_id = ? AND id IN ({placeholders})
                ORDER BY started_at DESC, id DESC
                """,
                [session_id, *turn_ids],
            ).fetchall()

        events = [
            {
                "type": "event",
                "seq": int(item["seq"]),
                "turnId": str(item["turn_id"]),
                "sessionId": session_id,
                "name": str(item["name"]),
                "ts": float(item["ts"]),
                "data": json.loads(item["data"]),
            }
            for item in event_rows
        ]
        return {
            "events": events,
            "turns": [_turn_dict(row) for row in turn_rows],
            "lastSeq": last_seq,
            "oldestSeq": events[0]["seq"] if events else None,
            "newestSeq": events[-1]["seq"] if events else None,
            "hasMore": more_row is not None,
        }

    def list_tool_names_by_turns(
        self, session_id: str, turn_ids: Sequence[str]
    ) -> dict[str, list[str]]:
        """Batch-read ``tool_start`` tool names per turn, in seq order.

        One query per chunk of turn ids (never one query per turn): the chunk
        size stays below SQLite's bound-parameter limit. Turn ids with no
        matching events (old records, deleted events, unknown ids) map to an
        empty list. Event rows with malformed JSON or a non-string ``name``
        are skipped instead of failing the whole run list. Only tool names are
        returned; ``params`` never leaves the store.
        """
        requested = [str(turn_id) for turn_id in turn_ids if isinstance(turn_id, str) and turn_id]
        names: dict[str, list[str]] = {
            turn_id: [] for turn_id in dict.fromkeys(requested)
        }
        if not names:
            return names
        ids = list(names)
        chunk_size = 500
        with self._connection() as connection:
            for start in range(0, len(ids), chunk_size):
                chunk = ids[start : start + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = connection.execute(
                    f"""
                    SELECT turn_id, data FROM events
                    WHERE session_id = ?
                      AND name IN ('tool.start', 'tool_start')
                      AND turn_id IN ({placeholders})
                    ORDER BY seq ASC
                    """,
                    (session_id, *chunk),
                ).fetchall()
                for row in rows:
                    turn_id = str(row["turn_id"])
                    try:
                        payload = json.loads(row["data"])
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(payload, dict):
                        continue
                    name = payload.get("name")
                    if isinstance(name, str) and name:
                        names.setdefault(turn_id, []).append(name)
        return names

    def last_seq(self, session_id: str) -> int:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT COALESCE(MAX(seq), 0) AS seq FROM events WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        return int(row["seq"])

    def create_turn(
        self,
        session_id: str,
        request_id: str,
        text: str = "",
        turn_id: str | None = None,
        *,
        request_fingerprint: str | None = None,
        tool_budget: int | None = None,
    ) -> dict[str, Any]:
        identifier = turn_id or uuid.uuid4().hex
        with self._write_lock, self._connection() as connection:
            if connection.execute(
                "SELECT 1 FROM sessions WHERE id = ?", (session_id,)
            ).fetchone() is None:
                raise SessionNotFoundError(session_id)
            connection.execute(
                """
                INSERT INTO turns(
                    id, session_id, request_id, request_fingerprint, prompt,
                    started_at, tool_budget
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    identifier,
                    session_id,
                    request_id,
                    request_fingerprint,
                    text,
                    self._now(),
                    tool_budget,
                ),
            )
        return {"id": identifier, "turnId": identifier, "sessionId": session_id,
                "requestId": request_id, "status": "running", "prompt": text,
                "requestFingerprint": request_fingerprint,
                "toolBudget": tool_budget}

    def finish_turn(
        self,
        turn_id: str,
        status: str = "done",
        reply: str | None = None,
        error: str | None = None,
        *,
        tool_calls: int | None = None,
        tool_budget: int | None = None,
        budget_exhausted: bool | None = None,
    ) -> None:
        """Settle a turn; budget fields are only written when provided.

        ``COALESCE`` keeps a later call (for example a recovery path) from
        clearing values a completed turn already carries.
        """
        exhausted = None if budget_exhausted is None else (1 if budget_exhausted else 0)
        with self._write_lock, self._connection() as connection:
            connection.execute(
                """
                UPDATE turns SET status = ?, reply = ?, error = ?,
                    finished_at = ?,
                    tool_calls = COALESCE(?, tool_calls),
                    tool_budget = COALESCE(?, tool_budget),
                    budget_exhausted = COALESCE(?, budget_exhausted)
                WHERE id = ?
                """,
                (
                    status,
                    reply,
                    error,
                    self._now(),
                    tool_calls,
                    tool_budget,
                    exhausted,
                    turn_id,
                ),
            )

    def list_turns(
        self, session_id: str, limit: int | None = None
    ) -> list[dict[str, Any]]:
        """Run records for one session, newest first (``turns`` is the log)."""
        query = "SELECT * FROM turns WHERE session_id = ? ORDER BY started_at DESC, id"
        args: list[Any] = [session_id]
        if limit is not None:
            query += " LIMIT ?"
            args.append(max(1, int(limit)))
        with self._connection() as connection:
            rows = connection.execute(query, args).fetchall()
        return [_turn_dict(row) for row in rows]

    def get_turn(self, turn_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM turns WHERE id = ?", (turn_id,)).fetchone()
        return _turn_dict(row) if row is not None else None

    def get_turn_by_request(
        self, session_id: str, request_id: str
    ) -> dict[str, Any] | None:
        """The turn a client already submitted for ``(session_id, request_id)``.

        ``turns`` carries ``UNIQUE(session_id, request_id)``, so this is the
        idempotency lookup used before creating a new turn: a retried prompt
        with the same request id must return the existing row instead of
        running the model and its tools a second time.
        """
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT * FROM turns
                WHERE session_id = ? AND request_id = ?
                ORDER BY started_at, id
                LIMIT 1
                """,
                (session_id, request_id),
            ).fetchone()
        return _turn_dict(row) if row is not None else None

    def active_turn(self, session_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT * FROM turns WHERE session_id = ? AND status = 'running'
                ORDER BY started_at DESC LIMIT 1
                """,
                (session_id,),
            ).fetchone()
        return _turn_dict(row) if row is not None else None

    @staticmethod
    def _recovery_tool_capabilities(tool: str, params: dict[str, Any]) -> set[str]:
        """按工具名与参数解析能力标签；解析失败返回空集合。"""
        try:
            from tools import registry

            spec = registry.TOOL_REGISTRY.get(tool)
            if spec is None:
                return set()
            return set(registry.effective_capabilities(spec, params or {}))
        except Exception:  # noqa: BLE001 - 能力标签缺失不得阻断恢复
            return set()

    @classmethod
    def _recovery_tool_summary(
        cls,
        tool: str,
        params: dict[str, Any],
        result: dict[str, Any] | None = None,
    ) -> tuple[str, str]:
        """生成一句话摘要与目标（复用 F11 的摘要逻辑并脱敏）。"""
        from agent.logging_setup import redact_text

        caps = sorted(cls._recovery_tool_capabilities(tool, params))
        try:
            from .actions import build_action_summary

            summary, target = build_action_summary(tool, params or {}, result, caps)
        except Exception:  # noqa: BLE001 - 摘要失败回退工具名
            summary, target = tool, ""
        return (
            redact_text(str(summary or tool))[:240],
            redact_text(str(target or ""))[:200],
        )

    def _build_recovery_pending(
        self, connection: sqlite3.Connection, session_id: str, turn_id: str
    ) -> dict[str, Any]:
        """从 turn 的 tool.start/tool.end 事件重建断点（F7）。"""
        rows = connection.execute(
            """
            SELECT name, data FROM events
            WHERE session_id = ? AND turn_id = ?
            ORDER BY seq
            """,
            (session_id, turn_id),
        ).fetchall()
        starts: list[dict[str, Any]] = []
        completed: list[str] = []
        for row in rows:
            event_name = str(row["name"] or "")
            try:
                data = json.loads(row["data"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            if event_name in (protocol.EVENT_TOOL_START, "tool_start"):
                params = data.get("params")
                starts.append(
                    {
                        "tool": str(data.get("name") or ""),
                        "params": params if isinstance(params, dict) else {},
                        "callId": str(data.get("callId") or ""),
                        "matched": False,
                        "result": None,
                    }
                )
            elif event_name in (protocol.EVENT_TOOL_END, "tool_end"):
                result = data.get("result")
                if not isinstance(result, dict):
                    result = {"ok": bool(data.get("ok"))}
                call_id = str(data.get("callId") or "")
                tool_name = str(data.get("name") or "")
                matched: dict[str, Any] | None = None
                if call_id:
                    for start in starts:
                        if not start["matched"] and start["callId"] == call_id:
                            matched = start
                            break
                if matched is None:
                    for start in starts:
                        if not start["matched"] and start["tool"] == tool_name:
                            matched = start
                            break
                if matched is not None:
                    matched["matched"] = True
                    matched["result"] = result
                    if bool(result.get("ok")):
                        summary, _target = self._recovery_tool_summary(
                            matched["tool"], matched["params"], result
                        )
                        if summary:
                            completed.append(summary)
                elif tool_name and bool(result.get("ok")):
                    summary, _target = self._recovery_tool_summary(
                        tool_name, {}, result
                    )
                    if summary:
                        completed.append(summary)

        unfinished = [start for start in starts if not start["matched"] and start["tool"]]
        blocked = unfinished[-1] if unfinished else None
        blocked_at = _UNKNOWN_RECOVERY_STEP
        blocked_tool = ""
        caps: set[str] = set()
        if blocked is not None:
            _summary, target = self._recovery_tool_summary(
                blocked["tool"], blocked["params"], None
            )
            blocked_at = (
                f"{blocked['tool']} {target}".strip() if target else blocked["tool"]
            )
            blocked_tool = blocked["tool"]
            caps = self._recovery_tool_capabilities(blocked_tool, blocked["params"])
        pending: dict[str, Any] = {
            "completed": completed,
            "blockedAt": blocked_at or _UNKNOWN_RECOVERY_STEP,
            "resumable": True,
            "recovered": True,
            "source": "crash_recovery",
            "turnId": turn_id,
        }
        if blocked_tool:
            pending["blockedTool"] = blocked_tool
        if blocked_tool and (caps & _RECOVERY_REAPPROVAL_CAPABILITIES):
            pending["uncertain"] = True
            pending["note"] = UNCERTAIN_STEP_NOTE
            pending["requiresApproval"] = [blocked_tool]
        return pending

    def recover_running_turns(self) -> int:
        """Mark turns left ``running`` by a dead process as outcome unknown.

        A turn only leaves ``running`` when the worker finishes it. If the
        daemon is killed mid-turn the row stays ``running`` forever and the
        session looks busy to every later start. On startup every such row is
        closed with ``outcome_unknown``: the process cannot know whether the
        tool side effects ran, so the turn is neither a success nor a plain
        failure and is never replayed automatically. An existing error detail
        is preserved; only a missing one gets the recovery message.

        F7: for every recovered turn a checkpoint (``completed`` /
        ``blockedAt`` / uncertain-step note) is written into
        ``sessions.pending`` so the user can say 「继续」.

        Returns the number of recovered turns.
        """
        checkpoints: list[dict[str, Any]] = []
        with self._write_lock, self._connection() as connection:
            rows = connection.execute(
                """
                SELECT id, session_id FROM turns
                WHERE status = 'running'
                ORDER BY started_at, id
                """
            ).fetchall()
            cursor = connection.execute(
                """
                UPDATE turns
                SET status = ?,
                    error = CASE
                        WHEN error IS NULL OR error = '' THEN ?
                        ELSE error
                    END,
                    finished_at = ?
                WHERE status = 'running'
                """,
                (STATUS_OUTCOME_UNKNOWN, RECOVERY_ERROR_MESSAGE, self._now()),
            )
            recovered = int(cursor.rowcount or 0)
            for row in rows:
                session_id = str(row["session_id"])
                turn_id = str(row["id"])
                try:
                    pending = self._build_recovery_pending(
                        connection, session_id, turn_id
                    )
                except Exception:  # noqa: BLE001 - 单个断点失败不阻断恢复
                    logger.exception(
                        "Could not rebuild checkpoint for turn %s", turn_id
                    )
                    pending = {
                        "completed": [],
                        "blockedAt": _UNKNOWN_RECOVERY_STEP,
                        "resumable": True,
                        "recovered": True,
                        "source": "crash_recovery",
                        "turnId": turn_id,
                    }
                connection.execute(
                    "UPDATE sessions SET pending = ? WHERE id = ?",
                    (json.dumps(pending, ensure_ascii=False), session_id),
                )
                checkpoints.append(
                    {
                        "session_id": session_id,
                        "turn_id": turn_id,
                        "pending": pending,
                    }
                )
        self.recovered_checkpoints = checkpoints
        return recovered

    def create_approval(
        self,
        session_id: str,
        tool: str,
        params: dict[str, Any] | None = None,
        denial: dict[str, Any] | None = None,
        turn_id: str | None = None,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        identifier = approval_id or uuid.uuid4().hex
        with self._write_lock, self._connection() as connection:
            connection.execute(
                """
                INSERT INTO approvals(id, session_id, turn_id, tool, params, denial, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    identifier,
                    session_id,
                    turn_id,
                    tool,
                    json.dumps(params or {}, ensure_ascii=False),
                    json.dumps(denial or {}, ensure_ascii=False),
                    self._now(),
                ),
            )
            row = connection.execute(
                "SELECT * FROM approvals WHERE id = ?", (identifier,)
            ).fetchone()
        assert row is not None
        return _approval_dict(row)

    def resolve_approval(self, approval_id: str, decision: str) -> dict[str, Any] | None:
        with self._write_lock, self._connection() as connection:
            connection.execute(
                """
                UPDATE approvals SET status = 'resolved', decision = ?,
                    resolved_at = ? WHERE id = ? AND status = 'pending'
                """,
                (decision, self._now(), approval_id),
            )
            row = connection.execute(
                "SELECT * FROM approvals WHERE id = ?", (approval_id,)
            ).fetchone()
        return _approval_dict(row) if row is not None else None

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM approvals WHERE id = ?", (approval_id,)
            ).fetchone()
        return _approval_dict(row) if row is not None else None

    def is_tool_always_allowed(self, session_id: str, tool: str) -> bool:
        """True when a *legacy* ``allow_always`` row exists for the tool.

        Current daemons never write such rows (the decision is downgraded to
        ``allow_once``); this only inspects rows persisted by older versions so
        cleanup/migration can be verified. Such rows are never honoured.
        """
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT 1 FROM approvals
                WHERE session_id = ? AND tool = ? AND decision = 'allow_always'
                LIMIT 1
                """,
                (session_id, tool),
            ).fetchone()
        return row is not None

    def clear_session_always_allowed(self, session_id: str) -> int:
        """Delete legacy ``allow_always`` decisions of a session.

        Older versions persisted these grants; current daemons downgrade every
        approval to ``allow_once`` and clear leftovers when a session starts.
        Returns the number of rows removed.
        """
        with self._write_lock, self._connection() as connection:
            cursor = connection.execute(
                """
                DELETE FROM approvals
                WHERE session_id = ? AND decision = 'allow_always'
                """,
                (session_id,),
            )
        return int(cursor.rowcount or 0)

    def pending_approvals(self, session_id: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM approvals WHERE status = 'pending'"
        args: tuple[Any, ...] = ()
        if session_id is not None:
            query += " AND session_id = ?"
            args = (session_id,)
        with self._connection() as connection:
            rows = connection.execute(query + " ORDER BY created_at", args).fetchall()
        return [_approval_dict(row) for row in rows]

    def _session_history_path(self, session_id: str) -> Path | None:
        """``<data_dir>/sessions/<id>/history.json``, or ``None`` if it escapes."""
        sessions_root = (self.data_dir / "sessions").resolve()
        target = (sessions_root / session_id / "history.json").resolve()
        if not target.is_relative_to(sessions_root):
            return None
        return target

    def _history_snapshot(self, session_id: str) -> str:
        """Snapshot the model history of a session as JSON text.

        The on-disk file is JSONL (or a legacy JSON array); ``read_history``
        handles both. The checkpoint itself still stores a JSON array string
        so restoring/old checkpoints keep the same upper-layer semantics.
        A missing/corrupt file is snapshotted as an empty list: that is exactly
        what ``load_history`` feeds the model in that state, so restoring the
        checkpoint must reproduce it instead of leaving post-checkpoint turns
        behind.
        """
        path = self._session_history_path(session_id)
        if path is None:
            return "[]"
        try:
            entries = read_history(path)
        except Exception:  # noqa: BLE001 - snapshot must never break a turn
            logger.warning("读取会话历史快照失败（按空处理）：%s", path, exc_info=True)
            return "[]"
        return json.dumps(entries, ensure_ascii=False)

    def create_checkpoint(
        self, session_id: str, label: str = ""
    ) -> dict[str, Any] | None:
        """Snapshot the session config, event position and model history.

        The snapshot is read in the same transaction that writes the row, so
        the stored ``last_seq``/``state_version``/history belong to one
        consistent session state. Returns ``None`` when the session does not
        exist.
        """
        identifier = uuid.uuid4().hex
        with self._write_lock, self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
            if row is None:
                return None
            history = self._history_snapshot(session_id)
            seq_row = connection.execute(
                "SELECT COALESCE(MAX(seq), 0) AS seq FROM events WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            config = {
                "model": row["model"],
                "permission_mode": row["permission_mode"],
                "mode": row["mode"],
                "title": row["title"],
                "archived": bool(row["archived"]),
            }
            connection.execute(
                """
                INSERT INTO session_checkpoints(
                    id, session_id, label, last_seq, state_version, config,
                    history, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    identifier,
                    session_id,
                    label,
                    int(seq_row["seq"]),
                    int(row["state_version"]),
                    json.dumps(config, ensure_ascii=False),
                    history,
                    self._now(),
                ),
            )
            checkpoint = connection.execute(
                "SELECT * FROM session_checkpoints WHERE id = ?", (identifier,)
            ).fetchone()
        assert checkpoint is not None
        return _checkpoint_dict(checkpoint)

    def list_checkpoints(self, session_id: str) -> list[dict[str, Any]]:
        """Newest checkpoint first."""
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM session_checkpoints
                WHERE session_id = ? ORDER BY created_at DESC, id
                """,
                (session_id,),
            ).fetchall()
        return [_checkpoint_dict(row) for row in rows]

    def get_checkpoint(
        self, session_id: str, checkpoint_id: str
    ) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT * FROM session_checkpoints
                WHERE id = ? AND session_id = ?
                """,
                (checkpoint_id, session_id),
            ).fetchone()
        return _checkpoint_dict(row) if row is not None else None

    def restore_checkpoint(
        self, session_id: str, checkpoint_id: str
    ) -> dict[str, Any] | None:
        """Rewind a session's events, config and model history to a checkpoint.

        Everything the checkpoint did not contain is dropped: events past its
        sequence, turns started after it, and pending approvals (which belong
        to a turn that is being rewound). The session config and state version
        are restored from the snapshot and ``updated_at`` is bumped so the
        session list reorders.

        The history file is written inside the same SQLite transaction. If the
        current file cannot be read (so it could not be put back after a
        failed commit), the restore is refused before any database mutation
        and ``HistoryRestoreError`` is raised. If the write fails, the
        transaction is rolled back and ``HistoryRestoreError`` is raised, so
        no half-restored state is reported. If the commit itself fails after
        the file was replaced, the previous file bytes are put back (best
        effort). A legacy checkpoint with no history snapshot restores only
        the database and reports ``historyRestored=False`` plus a warning.

        Returns the checkpoint plus the restored session summary, or ``None``
        when either row is unknown.
        """
        history_path: Path | None = None
        previous_history: bytes | None = None
        history_written = False
        try:
            with self._write_lock, self._connection() as connection:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT * FROM sessions WHERE id = ?", (session_id,)
                ).fetchone()
                if row is None:
                    return None
                checkpoint = connection.execute(
                    """
                    SELECT * FROM session_checkpoints
                    WHERE id = ? AND session_id = ?
                    """,
                    (checkpoint_id, session_id),
                ).fetchone()
                if checkpoint is None:
                    return None
                config = json.loads(checkpoint["config"])
                created_at = float(checkpoint["created_at"])
                snapshot = checkpoint["history"]
                history_warning: str | None = None
                history_restored = False
                if snapshot is None:
                    history_warning = (
                        "checkpoint has no history snapshot (created by an "
                        "older daemon); model history was not rewound"
                    )
                else:
                    history_path = self._session_history_path(session_id)
                    if history_path is None:
                        raise HistoryRestoreError(
                            "session history path escapes the sessions directory"
                        )
                    # Read the current bytes before mutating SQLite: if they
                    # are unavailable, a later commit failure could not put
                    # the old history back, and overwriting the file would
                    # destroy the only copy. Abort while nothing changed.
                    try:
                        previous_history = history_path.read_bytes()
                    except FileNotFoundError:
                        previous_history = None
                    except OSError as exc:
                        raise HistoryRestoreError(
                            "cannot back up the current session history; "
                            f"restore aborted: {exc}"
                        ) from exc
                connection.execute(
                    "DELETE FROM events WHERE session_id = ? AND seq > ?",
                    (session_id, int(checkpoint["last_seq"])),
                )
                connection.execute(
                    """
                    DELETE FROM approvals
                    WHERE session_id = ? AND status = 'pending'
                    """,
                    (session_id,),
                )
                connection.execute(
                    "DELETE FROM turns WHERE session_id = ? AND started_at > ?",
                    (session_id, created_at),
                )
                connection.execute(
                    """
                    UPDATE sessions SET model = ?, permission_mode = ?, mode = ?,
                        title = ?, archived = ?, state_version = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        config.get("model"),
                        config.get("permission_mode"),
                        config.get("mode", "normal"),
                        config.get("title"),
                        1 if config.get("archived") else 0,
                        int(checkpoint["state_version"]),
                        self._now(),
                        session_id,
                    ),
                )
                if snapshot is not None:
                    # Written last, just before the commit: a failure here
                    # rolls the database changes back.
                    assert history_path is not None
                    try:
                        _write_history_atomic(history_path, snapshot)
                    except OSError as exc:
                        raise HistoryRestoreError(str(exc)) from exc
                    history_written = True
                    history_restored = True
                restored = connection.execute(
                    "SELECT * FROM sessions WHERE id = ?", (session_id,)
                ).fetchone()
        except BaseException:
            if history_written and history_path is not None:
                _restore_history_file(history_path, previous_history)
            raise
        assert restored is not None
        return {
            "checkpoint": _checkpoint_dict(checkpoint),
            "session": _session_summary(restored),
            "historyRestored": history_restored,
            "historyWarning": history_warning,
        }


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


# Functional entry points keep persistence convenient for embedding and tests.
def create_schema(data_dir: str | Path | None = None) -> Store:
    return Store(data_dir)


def append_event(store: Store, session_id: str, event: dict[str, Any]) -> None:
    store.append_event(session_id, event)


def list_events(
    store: Store,
    session_id: str,
    after_seq: int = 0,
    *,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    return store.list_events(session_id, after_seq, limit=limit)


def upsert_session(store: Store, session_id: str, **kwargs: Any) -> dict[str, Any]:
    return store.upsert_session(session_id, **kwargs)


def list_sessions(store: Store, include_archived: bool = False) -> list[dict[str, Any]]:
    return store.list_sessions(include_archived)


def delete_session(store: Store, session_id: str) -> bool:
    return store.delete_session(session_id)


def create_turn(store: Store, session_id: str, request_id: str, text: str = "", **kwargs: Any) -> dict[str, Any]:
    return store.create_turn(session_id, request_id, text, **kwargs)


def finish_turn(store: Store, turn_id: str, status: str = "done", **kwargs: Any) -> None:
    store.finish_turn(turn_id, status, **kwargs)


def create_approval(store: Store, session_id: str, tool: str, **kwargs: Any) -> dict[str, Any]:
    return store.create_approval(session_id, tool, **kwargs)


def resolve_approval(store: Store, approval_id: str, decision: str) -> dict[str, Any] | None:
    return store.resolve_approval(approval_id, decision)


def recover_running_turns(store: Store) -> int:
    return store.recover_running_turns()
