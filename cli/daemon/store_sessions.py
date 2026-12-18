"""Store 会话与事件读写（由 :class:`daemon.store.Store` 混入）。"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Sequence
from typing import Any

from . import protocol
from .store_base import _session_dict, _session_summary, _turn_dict

logger = logging.getLogger("daemon.store")


class StoreSessionsMixin:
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
