"""Blocking agent turns adapted to durable daemon protocol events."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent.config import get_settings
from agent.context import TurnContext
from agent.graph import pop_last_empty_reply, run_agent
from agent.llm import (
    AUTH_ERROR_MESSAGE,
    GATEWAY_ERROR_MESSAGE,
    GENERIC_ERROR_MESSAGE,
    TIMEOUT_ERROR_MESSAGE,
    StreamCallbacks,
    get_last_usage,
)
from tools import patch_tool

from . import protocol
from .approvals import ApprovalRegistry
from .events import EventHub
from .snapshot_guard import SnapshotDecision, SnapshotGuard
from .store import STATUS_PAUSED_BUDGET, Store

logger = logging.getLogger(__name__)


from .runtime_helpers import (  # noqa: F401
    STATUS_EMPTY_REPLY,
    BusyError,
    RequestConflictError,
    TurnCancelled,
    ActiveTurn,
    _MODEL_ERROR_CODES,
    _RESERVED_SESSION_IDS,
    _SESSION_ID_RE,
    _TOOL_RISK,
    _approval_preview,
    _model_error_code,
    request_fingerprint,
    validate_session_id,
)
from .runtime_approval import RuntimeApprovalMixin
from .runtime_turn import RuntimeTurnMixin

logger = logging.getLogger("daemon.runtime")


class Runtime(RuntimeApprovalMixin, RuntimeTurnMixin):
    def __init__(
        self,
        store: Store,
        events: EventHub,
        approvals: ApprovalRegistry | None = None,
        *,
        data_dir: str | Path | None = None,
        approval_timeout: float = 60.0,
    ) -> None:
        self.store = store
        self.events = events
        self.approvals = approvals or ApprovalRegistry()
        self.data_dir = Path(data_dir) if data_dir is not None else store.db_path.parent.parent
        self.approval_timeout = approval_timeout
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="daemon-turn")
        self._state_lock = threading.RLock()
        self._session_locks: dict[str, threading.Lock] = {}
        self._active: dict[str, ActiveTurn] = {}
        self._session_taint: dict[str, dict[str, Any]] = {}
        self._closed = False

    def _session_lock(self, session_id: str) -> threading.Lock:
        with self._state_lock:
            return self._session_locks.setdefault(session_id, threading.Lock())

    def session_lock(self, session_id: str) -> threading.Lock:
        """The per-session turn lock.

        A caller that must not race a turn (deleting a session, say) holds
        this lock while it works; a non-blocking acquire tells it whether a
        turn is running.
        """
        return self._session_lock(session_id)

    def _existing_turn(
        self, session_id: str, request_id: str, fingerprint: str
    ) -> dict[str, Any] | None:
        """Idempotent match, explicit conflict, or ``None`` for a new turn.

        A ``NULL`` fingerprint means the row predates fingerprints. Its payload
        cannot be compared, so it keeps the legacy behaviour and is treated as
        the idempotent match: a legitimate retry must not be rejected, and the
        stored turn is returned (never replayed).
        """
        existing = self.store.get_turn_by_request(session_id, request_id)
        if existing is None:
            return None
        stored = existing.get("request_fingerprint")
        if stored is None:
            logger.debug(
                "Legacy turn %s for requestId %s has no fingerprint; "
                "treating the resend as idempotent",
                existing.get("id"),
                request_id,
            )
            return existing
        if stored != fingerprint:
            raise RequestConflictError(session_id, request_id)
        return existing

    def is_streaming(self, session_id: str) -> bool:
        with self._state_lock:
            return session_id in self._active

    def active_turn_snapshots(self) -> list[dict[str, str]]:
        """Read-only snapshot of currently active turns (one entry per session).

        Consumed by ``GET /api/sessions`` to expose parallel progress. It only
        copies identifiers under the state lock; turn timestamps/status and
        event progress are read separately in one batch by the server.
        """
        with self._state_lock:
            return [
                {
                    "sessionId": active.session_id,
                    "turnId": active.id,
                    "requestId": active.request_id,
                }
                for active in self._active.values()
            ]

    def start_turn(
        self,
        session_id: str,
        request_id: str,
        text: str,
        *,
        model: str | None = None,
        permission_mode: str | None = None,
        mode: str = "normal",
        schedule_id: str | None = None,
        agent_schedule: bool = False,
        persist_permission: bool = True,
    ) -> dict[str, Any]:
        if not text.strip():
            raise ValueError("Prompt text must not be empty")
        session_id = validate_session_id(session_id)
        fingerprint = request_fingerprint(
            text, mode=mode, model=model, permission_mode=permission_mode
        )
        with self._state_lock:
            if self._closed:
                raise RuntimeError("Runtime is closed")
        # B07：同一个 requestId 的重发只有在负载完全一致时才是幂等请求。
        # 必须在拿会话锁之前判断，否则重复请求会撞上 BusyError（回合仍在
        # 跑）；负载不一致则显式冲突，不能静默返回旧回合。
        existing_turn = self._existing_turn(session_id, request_id, fingerprint)
        if existing_turn is not None:
            return existing_turn
        lock = self._session_lock(session_id)
        if not lock.acquire(blocking=False):
            # 上面的查询与拿锁之间可能有并发重复请求已经创建了 turn；
            # 再查一次：同一负载返回同一个 turn，不同负载报冲突。
            existing_turn = self._existing_turn(
                session_id, request_id, fingerprint
            )
            if existing_turn is not None:
                return existing_turn
            raise BusyError(session_id)

        try:
            settings = get_settings()
            existing = self.store.get_session(session_id)
            selected_model = model or (existing or {}).get("model") or settings.default_model or settings.model
            session_permission = (
                (existing or {}).get("permission_mode")
                or settings.permission_mode
            )
            selected_permission = permission_mode or session_permission
            stored_permission = (
                selected_permission if persist_permission else session_permission
            )
            self.store.upsert_session(
                session_id,
                model=selected_model,
                permission_mode=stored_permission,
                mode=mode,
            )
            # ``allow_always`` is no longer a supported decision: every call
            # asks again. Drop legacy grants persisted by older versions so
            # they can never be reused (they are not read any more either).
            self.store.clear_session_always_allowed(session_id)
            turn = self.store.create_turn(
                session_id,
                request_id,
                text,
                request_fingerprint=fingerprint,
                tool_budget=max(0, int(settings.tool_call_limit)),
            )
            active = ActiveTurn(
                turn["id"],
                request_id,
                session_id,
                threading.Event(),
                schedule_id=schedule_id,
                agent_schedule=agent_schedule,
            )
            with self._state_lock:
                self._active[session_id] = active
            sessions_root = (self.data_dir / "sessions").resolve()
            history_file = (sessions_root / session_id / "history.json").resolve()
            if not history_file.is_relative_to(sessions_root):
                raise ValueError("sessionId escapes the sessions directory")
            history_file.parent.mkdir(parents=True, exist_ok=True)
            self._executor.submit(
                self._run_turn,
                active,
                lock,
                text,
                history_file,
                mode,
                selected_model,
                selected_permission,
            )
            return turn
        except BaseException as exc:
            with self._state_lock:
                current = self._active.get(session_id)
                if current is not None and current.request_id == request_id:
                    self._active.pop(session_id, None)
            turn = locals().get("turn")
            if isinstance(turn, dict):
                try:
                    self.store.finish_turn(turn["id"], "error", error=str(exc))
                except Exception:
                    logger.exception("Could not mark failed turn %s", turn.get("id"))
            lock.release()
            raise

    submit = start_turn

    # 「继续」意图识别：短句且语义明确才注入断点，避免把普通提问当成续做。
    _RESUME_WORDS = (
        "继续",
        "接着",
        "接着做",
        "接着干",
        "往下做",
        "你刚才没做完",
        "没做完",
        "continue",
        "go on",
    )

    def _is_resume_prompt(self, text: str) -> bool:
        """判断用户这一句是不是「继续上一轮断点」。"""
        stripped = (text or "").strip().lower()
        if not stripped or len(stripped) > 40:
            return False
        return any(word in stripped for word in self._RESUME_WORDS)

    @staticmethod
    def _pending_force_tools(pending: Any) -> list[str]:
        """F7：断点中要求续做时重新审批的工具名列表。"""
        data = pending if isinstance(pending, dict) else {}
        raw = data.get("requiresApproval")
        if raw is None:
            raw = data.get("reapproveTools")
        if isinstance(raw, str):
            items: list[Any] = [raw]
        elif isinstance(raw, (list, tuple, set, frozenset)):
            items = list(raw)
        else:
            items = []
        blocked = data.get("blockedTool")
        if data.get("uncertain") and isinstance(blocked, str) and blocked.strip():
            items.append(blocked)
        result: list[str] = []
        for item in items:
            name = str(item or "").strip()
            if name and name not in result:
                result.append(name)
        return result

    @classmethod
    def _with_pending_context(cls, text: str, pending: Any, *, header: str) -> str:
        """把断点（completed / blockedAt）并入用户输入。"""
        data = pending if isinstance(pending, dict) else {}
        completed = data.get("completed") or []
        blocked = data.get("blockedAt") or "未知步骤"
        done_text = "、".join(str(item) for item in completed) or "（无）"
        lines = [
            text,
            "",
            f"[{header}]",
            f"- 已完成：{done_text}",
            f"- 卡在：{blocked}",
        ]
        note = data.get("note")
        if not note and data.get("uncertain"):
            note = "该步结果未知，继续前先核实"
        if note:
            lines.append(f"- 注意：{note}")
        forced = cls._pending_force_tools(data)
        if forced:
            lines.append(f"- 续做时必须重新审批：{'、'.join(forced)}")
        lines.append("只执行尚未完成的部分；已完成的步骤不要重跑。")
        return "\n".join(lines)

    @staticmethod
    def _pending_tainted(pending: Any) -> bool:
        """A5：断点里的污染初值；老数据没有该字段时按 True 处理（保守）。"""
        data = pending if isinstance(pending, dict) else {}
        if "tainted" in data:
            return bool(data.get("tainted"))
        return True

    @staticmethod
    def _pending_taint_sources(pending: Any) -> list[dict[str, str]]:
        """C2：断点里记录的外部来源；老数据没有时为空。"""
        data = pending if isinstance(pending, dict) else {}
        raw = data.get("taint_sources")
        if not isinstance(raw, list):
            return []
        sources: list[dict[str, str]] = []
        for item in raw:
            if isinstance(item, dict) and item.get("source"):
                sources.append(
                    {
                        "tool": str(item.get("tool") or ""),
                        "source": str(item.get("source") or ""),
                    }
                )
        return sources[-10:]

    def _apply_pending_resume_state(
        self, session_id: str, text: str
    ) -> tuple[str, list[str], bool, list[dict[str, str]]]:
        """续做时返回（输入、重新审批工具、tainted 初值、污染来源）。"""
        if not self._is_resume_prompt(text):
            return text, [], False, []
        try:
            pending = self.store.get_session_pending(session_id)
        except Exception:  # noqa: BLE001 - 读断点失败不得阻断本轮
            logger.exception("Could not read session pending for %s", session_id)
            return text, [], False, []
        if not pending:
            return text, [], False, []
        return (
            self._with_pending_context(
                text,
                pending,
                header="上一轮中断点，请从这里接着做，不要从头重新规划",
            ),
            self._pending_force_tools(pending),
            self._pending_tainted(pending),
            self._pending_taint_sources(pending),
        )

    def _apply_pending_resume_with_tools(
        self, session_id: str, text: str
    ) -> tuple[str, list[str]]:
        """续做时返回（并入断点的输入，必须重新审批的工具名）。"""
        round_text, forced, _tainted, _sources = self._apply_pending_resume_state(
            session_id, text
        )
        return round_text, forced

    def _apply_pending_resume(self, session_id: str, text: str) -> str:
        """有断点且用户要求继续时，把断点上下文并入本轮用户输入。

        返回改写后的输入；不满足条件时原样返回。断点不会在此时清除——
        本轮若仍未做完，应保留原断点并更新它。
        """
        round_text, _forced = self._apply_pending_resume_with_tools(
            session_id, text
        )
        return round_text

    def _save_pending(self, session_id: str, pending: Any) -> None:
        """把预算耗尽时的断点写入会话；失败只记日志。"""
        if not isinstance(pending, dict):
            return
        try:
            self.store.set_session_pending(session_id, pending)
        except Exception:  # noqa: BLE001 - bookkeeping 不得破坏结束
            logger.exception("Could not persist session pending for %s", session_id)

    def abort(self, session_id: str, request_id: str | None = None) -> bool:
        with self._state_lock:
            active = self._active.get(session_id)
            if active is None or (
                request_id is not None and active.request_id != request_id
            ):
                return False
            active.cancel.set()
        for pending in self.approvals.pending(session_id):
            self.approvals.resolve(pending["id"], protocol.APPROVAL_DENY)
        return True

    def _emit(self, active: ActiveTurn, name: str, data: dict[str, Any]) -> None:
        if active.cancel.is_set():
            raise TurnCancelled()
        self.events.publish(active.session_id, active.id, name, data)


    def clear_session_grants(self, session_id: str) -> None:
        """Drop persisted legacy ``allow_always`` grants for one session."""
        self.store.clear_session_always_allowed(session_id)


    def close(self) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            active = list(self._active.values())
        for turn in active:
            turn.cancel.set()
        for approval in self.approvals.pending():
            self.approvals.resolve(approval["id"], protocol.APPROVAL_DENY)
        self._executor.shutdown(wait=True, cancel_futures=True)


DaemonRuntime = Runtime
