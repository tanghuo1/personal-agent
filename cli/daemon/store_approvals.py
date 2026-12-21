"""Store 审批与检查点（由 :class:`daemon.store.Store` 混入）。"""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from agent.memory.history import read_history

from .redaction import redact_params

from .store_base import (
    HistoryRestoreError,
    _approval_dict,
    _checkpoint_dict,
    _restore_history_file,
    _session_summary,
    _write_history_atomic,
)

logger = logging.getLogger("daemon.store")


def _store_main_module():
    from . import store as _store

    return _store


class StoreApprovalsMixin:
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
                    json.dumps(redact_params(params or {}), ensure_ascii=False),
                    json.dumps(redact_params(denial or {}), ensure_ascii=False),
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
                        _store_main_module()._write_history_atomic(history_path, snapshot)
                    except OSError as exc:
                        raise HistoryRestoreError(str(exc)) from exc
                    history_written = True
                    history_restored = True
                restored = connection.execute(
                    "SELECT * FROM sessions WHERE id = ?", (session_id,)
                ).fetchone()
        except BaseException:
            if history_written and history_path is not None:
                _store_main_module()._restore_history_file(history_path, previous_history)
            raise
        assert restored is not None
        return {
            "checkpoint": _checkpoint_dict(checkpoint),
            "session": _session_summary(restored),
            "historyRestored": history_restored,
            "historyWarning": history_warning,
        }
