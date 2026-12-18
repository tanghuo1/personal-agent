"""Store 轮次与崩溃恢复（由 :class:`daemon.store.Store` 混入）。"""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from typing import Any

from . import protocol
from .store_base import (
    RECOVERY_ERROR_MESSAGE,
    SessionNotFoundError,
    STATUS_OUTCOME_UNKNOWN,
    UNCERTAIN_STEP_NOTE,
    _RECOVERY_REAPPROVAL_CAPABILITIES,
    _UNKNOWN_RECOVERY_STEP,
    _turn_dict,
)

logger = logging.getLogger("daemon.store")


class StoreTurnsMixin:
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
            # A5：崩溃前是否读过外部内容无法确定，续做按已污染处理（保守）。
            "tainted": True,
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
                        "tainted": True,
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
