"""SQLite persistence for daemon sessions, turns, events, and approvals."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from agent.config import get_settings

from . import protocol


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
    """Write a checkpoint's JSON history snapshot atomically."""
    _write_bytes_atomic(path, text.encode("utf-8"))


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
        with self._write_lock, self._connection() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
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
                    updated_at REAL NOT NULL DEFAULT (0)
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
                """
            )
            self._migrate_schema(connection)

    @staticmethod
    def _migrate_schema(connection: sqlite3.Connection) -> None:
        """Add columns introduced after the first release, idempotently.

        ``CREATE TABLE IF NOT EXISTS`` never touches an existing table, so a
        database created by an older build keeps its old shape. Every column
        added later is appended here with ``ALTER TABLE`` guarded by a
        ``PRAGMA table_info`` check, which makes the migration safe to run on
        every start.
        """
        columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(sessions)").fetchall()
        }
        if "title" not in columns:
            connection.execute("ALTER TABLE sessions ADD COLUMN title TEXT")
        if "archived" not in columns:
            connection.execute(
                "ALTER TABLE sessions ADD COLUMN archived INTEGER NOT NULL DEFAULT 0"
            )
        # B06：工具预算记录。旧库的 turns 表没有这三列，升级时补齐；
        # ``tool_budget`` 允许为空（旧轮次不知道当时的配置上限）。
        turn_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(turns)").fetchall()
        }
        if "tool_calls" not in turn_columns:
            connection.execute(
                "ALTER TABLE turns ADD COLUMN tool_calls INTEGER NOT NULL DEFAULT 0"
            )
        if "tool_budget" not in turn_columns:
            connection.execute("ALTER TABLE turns ADD COLUMN tool_budget INTEGER")
        if "budget_exhausted" not in turn_columns:
            connection.execute(
                "ALTER TABLE turns ADD COLUMN budget_exhausted INTEGER NOT NULL DEFAULT 0"
            )
        # B07：requestId 请求指纹。旧库/旧回合没有指纹（NULL），只能按
        # requestId 幂等匹配，不能判断负载是否变化；见 runtime 的冲突检查。
        if "request_fingerprint" not in turn_columns:
            connection.execute(
                "ALTER TABLE turns ADD COLUMN request_fingerprint TEXT"
            )
        # B08：checkpoint 同时快照每会话的模型历史（history.json）。
        # 旧库的 checkpoint 没有快照，迁移后为 NULL（无法回滚历史），
        # restore 会以 historyRestored=False + warning 明确告知。
        checkpoint_columns = {
            row["name"]
            for row in connection.execute(
                "PRAGMA table_info(session_checkpoints)"
            ).fetchall()
        }
        if "history" not in checkpoint_columns:
            connection.execute(
                "ALTER TABLE session_checkpoints ADD COLUMN history TEXT"
            )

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
        self, session_id: str, after_seq: int = 0
    ) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT seq, turn_id, name, ts, data FROM events
                WHERE session_id = ? AND seq > ? ORDER BY seq
                """,
                (session_id, int(after_seq)),
            ).fetchall()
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

    def recover_running_turns(self) -> int:
        """Mark turns left ``running`` by a dead process as outcome unknown.

        A turn only leaves ``running`` when the worker finishes it. If the
        daemon is killed mid-turn the row stays ``running`` forever and the
        session looks busy to every later start. On startup every such row is
        closed with ``outcome_unknown``: the process cannot know whether the
        tool side effects ran, so the turn is neither a success nor a plain
        failure and is never replayed automatically. An existing error detail
        is preserved; only a missing one gets the recovery message.

        Returns the number of recovered turns.
        """
        with self._write_lock, self._connection() as connection:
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
            return int(cursor.rowcount or 0)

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

        A missing/corrupt file is snapshotted as an empty list: that is exactly
        what ``load_history`` feeds the model in that state, so restoring the
        checkpoint must reproduce it instead of leaving post-checkpoint turns
        behind.
        """
        path = self._session_history_path(session_id)
        if path is None:
            return "[]"
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return "[]"
        except OSError:
            return "[]"
        try:
            parsed = json.loads(raw)
        except ValueError:
            return "[]"
        if not isinstance(parsed, list):
            return "[]"
        return json.dumps(parsed, ensure_ascii=False)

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


def list_events(store: Store, session_id: str, after_seq: int = 0) -> list[dict[str, Any]]:
    return store.list_events(session_id, after_seq)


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
