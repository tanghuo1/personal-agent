"""SQLite persistence for daemon sessions, turns, events, and approvals."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from agent.config import get_settings

from . import protocol


class SessionNotFoundError(KeyError):
    """Raised when a turn references a session that has not been created."""


class Store:
    """Small thread-safe SQLite store; each operation uses a fresh connection."""

    def __init__(self, data_dir: str | Path | None = None) -> None:
        base = Path(data_dir) if data_dir is not None else get_settings().data_dir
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
                    state_version INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL DEFAULT (0),
                    updated_at REAL NOT NULL DEFAULT (0)
                );
                CREATE TABLE IF NOT EXISTS turns (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'running',
                    prompt TEXT NOT NULL,
                    reply TEXT,
                    error TEXT,
                    started_at REAL NOT NULL DEFAULT (0),
                    finished_at REAL,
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
                """
            )

    def upsert_session(
        self,
        session_id: str,
        *,
        model: str | None = None,
        permission_mode: str | None = None,
        mode: str = "normal",
    ) -> dict[str, Any]:
        stamp = self._now()
        with self._write_lock, self._connection() as connection:
            connection.execute(
                """
                INSERT INTO sessions(id, model, permission_mode, mode, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    model = excluded.model,
                    permission_mode = excluded.permission_mode,
                    mode = excluded.mode,
                    state_version = sessions.state_version + 1,
                    updated_at = excluded.updated_at
                """,
                (session_id, model, permission_mode, mode, stamp, stamp),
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
        model_set: bool = False,
        permission_set: bool = False,
        mode_set: bool = False,
    ) -> dict[str, Any] | None:
        """Update only the provided session config fields; None when unknown.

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

    def list_sessions(self) -> list[dict[str, Any]]:
        """All sessions, newest update first."""
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM sessions ORDER BY updated_at DESC, id"
            ).fetchall()
        return [_session_dict(row) for row in rows]

    def append_event(self, session_id: str, event: dict[str, Any]) -> dict[str, Any]:
        """Persist an event and bump the session row in one transaction.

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
            connection.execute(
                """
                INSERT INTO events(session_id, seq, turn_id, name, ts, data)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    int(event["seq"]),
                    str(event["turnId"]),
                    str(event["name"]),
                    float(event["ts"]),
                    payload,
                ),
            )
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
    ) -> dict[str, Any]:
        identifier = turn_id or uuid.uuid4().hex
        with self._write_lock, self._connection() as connection:
            if connection.execute(
                "SELECT 1 FROM sessions WHERE id = ?", (session_id,)
            ).fetchone() is None:
                raise SessionNotFoundError(session_id)
            connection.execute(
                """
                INSERT INTO turns(id, session_id, request_id, prompt, started_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (identifier, session_id, request_id, text, self._now()),
            )
        return {"id": identifier, "turnId": identifier, "sessionId": session_id,
                "requestId": request_id, "status": "running", "prompt": text}

    def finish_turn(
        self,
        turn_id: str,
        status: str = "done",
        reply: str | None = None,
        error: str | None = None,
    ) -> None:
        with self._write_lock, self._connection() as connection:
            connection.execute(
                """
                UPDATE turns SET status = ?, reply = ?, error = ?,
                    finished_at = ? WHERE id = ?
                """,
                (status, reply, error, self._now(), turn_id),
            )

    def get_turn(self, turn_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM turns WHERE id = ?", (turn_id,)).fetchone()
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
        """True when the session previously answered ``allow_always`` for the tool."""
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
        """Forget every ``allow_always`` decision of a session.

        Used when the session's permission mode changes: the old grants were
        given under a different trust level and must not carry over.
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


def _session_dict(row: sqlite3.Row) -> dict[str, Any]:
    result = dict(row)
    result["sessionId"] = result["id"]
    return result


def _session_summary(row: sqlite3.Row) -> dict[str, Any]:
    """Protocol-shaped session summary (camelCase keys, as the UI expects)."""
    return {
        "id": row["id"],
        "model": row["model"],
        "permissionMode": row["permission_mode"],
        "mode": row["mode"],
        "stateVersion": int(row["state_version"]),
        "updatedAt": float(row["updated_at"]),
    }


def _turn_dict(row: sqlite3.Row) -> dict[str, Any]:
    result = dict(row)
    result.update(id=result["id"], turnId=result["id"], sessionId=result["session_id"],
                  requestId=result["request_id"])
    return result


def _approval_dict(row: sqlite3.Row) -> dict[str, Any]:
    result = dict(row)
    result["params"] = json.loads(result["params"])
    result["denial"] = json.loads(result["denial"])
    result.update(approvalId=result["id"], sessionId=result["session_id"],
                  turnId=result["turn_id"])
    return result


# Functional entry points keep persistence convenient for embedding and tests.
def create_schema(data_dir: str | Path | None = None) -> Store:
    return Store(data_dir)


def append_event(store: Store, session_id: str, event: dict[str, Any]) -> None:
    store.append_event(session_id, event)


def list_events(store: Store, session_id: str, after_seq: int = 0) -> list[dict[str, Any]]:
    return store.list_events(session_id, after_seq)


def upsert_session(store: Store, session_id: str, **kwargs: Any) -> dict[str, Any]:
    return store.upsert_session(session_id, **kwargs)


def create_turn(store: Store, session_id: str, request_id: str, text: str = "", **kwargs: Any) -> dict[str, Any]:
    return store.create_turn(session_id, request_id, text, **kwargs)


def finish_turn(store: Store, turn_id: str, status: str = "done", **kwargs: Any) -> None:
    store.finish_turn(turn_id, status, **kwargs)


def create_approval(store: Store, session_id: str, tool: str, **kwargs: Any) -> dict[str, Any]:
    return store.create_approval(session_id, tool, **kwargs)


def resolve_approval(store: Store, approval_id: str, decision: str) -> dict[str, Any] | None:
    return store.resolve_approval(approval_id, decision)
