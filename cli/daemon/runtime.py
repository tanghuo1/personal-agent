"""Blocking agent turns adapted to durable daemon protocol events."""

from __future__ import annotations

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
from agent.graph import run_agent
from agent.llm import StreamCallbacks, get_last_usage

from . import protocol
from .approvals import ApprovalRegistry
from .events import EventHub
from .store import STATUS_PAUSED_BUDGET, Store

logger = logging.getLogger(__name__)

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_RESERVED_SESSION_IDS = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}

# Tools whose ``allow_always`` must never be remembered: running shell
# commands is never "always" safe, so the daemon asks again every time.
_NEVER_PERSIST_ALWAYS: frozenset[str] = frozenset({"run_shell"})

# Cheap risk classification shown to the client with the approval request.
_TOOL_RISK: dict[str, str] = {
    "run_shell": "high",
    "write_file": "medium",
    "edit_file": "medium",
}


def validate_session_id(session_id: str) -> str:
    """Reject empty, traversal, reserved-device, and overlong session ids."""
    if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id):
        raise ValueError("sessionId must match ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
    if session_id.lower() in _RESERVED_SESSION_IDS:
        raise ValueError("sessionId is a reserved Windows device name")
    return session_id


class BusyError(RuntimeError):
    pass


class TurnCancelled(BaseException):
    """Control flow that passes through callback Exception-safe wrappers."""


@dataclass
class ActiveTurn:
    id: str
    request_id: str
    session_id: str
    cancel: threading.Event


class Runtime:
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
        self._always_allowed: dict[str, set[str]] = {}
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

    def is_streaming(self, session_id: str) -> bool:
        with self._state_lock:
            return session_id in self._active

    def start_turn(
        self,
        session_id: str,
        request_id: str,
        text: str,
        *,
        model: str | None = None,
        permission_mode: str | None = None,
        mode: str = "normal",
    ) -> dict[str, Any]:
        if not text.strip():
            raise ValueError("Prompt text must not be empty")
        session_id = validate_session_id(session_id)
        with self._state_lock:
            if self._closed:
                raise RuntimeError("Runtime is closed")
        # B07：同一个 requestId 的重发是幂等请求，不是新回合。必须在拿
        # 会话锁之前返回已存在的 turn，否则重复请求会撞上 BusyError（回合
        # 仍在跑）或再跑一次模型/工具（回合已结束）。
        existing_turn = self.store.get_turn_by_request(session_id, request_id)
        if existing_turn is not None:
            return existing_turn
        lock = self._session_lock(session_id)
        if not lock.acquire(blocking=False):
            # 上面的查询与拿锁之间可能有并发重复请求已经创建了 turn；
            # 再查一次，命中就返回同一个 turn，而不是报忙。
            existing_turn = self.store.get_turn_by_request(session_id, request_id)
            if existing_turn is not None:
                return existing_turn
            raise BusyError(session_id)

        try:
            settings = get_settings()
            existing = self.store.get_session(session_id)
            selected_model = model or (existing or {}).get("model") or settings.default_model or settings.model
            selected_permission = (
                permission_mode
                or (existing or {}).get("permission_mode")
                or settings.permission_mode
            )
            self.store.upsert_session(
                session_id,
                model=selected_model,
                permission_mode=selected_permission,
                mode=mode,
            )
            # A different permission mode means a different trust level: the
            # "always allow" grants of the old mode must not carry over.
            previous_permission = (existing or {}).get("permission_mode")
            if previous_permission and previous_permission != selected_permission:
                with self._state_lock:
                    self._always_allowed.pop(session_id, None)
                self.store.clear_session_always_allowed(session_id)
            turn = self.store.create_turn(
                session_id,
                request_id,
                text,
                tool_budget=max(0, int(settings.tool_call_limit)),
            )
            active = ActiveTurn(turn["id"], request_id, session_id, threading.Event())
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

    def _run_turn(
        self,
        active: ActiveTurn,
        lock: threading.Lock,
        text: str,
        history_file: Path,
        mode: str,
        model: str,
        permission_mode: str,
    ) -> None:
        reply = ""
        status = "done"
        error_message: str | None = None
        # B06：本轮工具预算。默认值保证即使 run_agent 被替换（测试/嵌入）
        # 也能在 run 记录里看到配置上限；真实运行由预算观察者回填。
        budget: dict[str, Any] = {
            "limit": max(0, int(get_settings().tool_call_limit)),
            "used": 0,
            "exhausted": False,
        }
        budget_observer = lambda info: budget.update(info)  # noqa: E731
        callbacks = StreamCallbacks(
            on_chunk=lambda chunk: self._emit(
                active, protocol.EVENT_ASSISTANT_DELTA, {"text": chunk}
            ),
            on_first_content=lambda _ts: self._check_cancel(active),
            on_tool_state=lambda name, state: self._tool_state(active, name, state),
            on_reasoning=lambda chunk: self._emit(
                active, protocol.EVENT_REASONING_DELTA, {"text": chunk}
            ),
            on_context=lambda snapshot: self._emit(
                active, protocol.EVENT_CONTEXT, snapshot
            ),
        )
        observer = lambda event, payload: self._tool_event(active, event, payload)  # noqa: E731
        approval_handler = lambda name, params, denial: self._approval(  # noqa: E731
            active, name, params, denial
        )
        try:
            self._emit(
                active,
                protocol.EVENT_TURN_START,
                {
                    "requestId": active.request_id,
                    "sessionId": active.session_id,
                    "text": text,
                    "mode": mode,
                    "toolBudget": budget["limit"],
                },
            )
            context = TurnContext(
                session_id=active.session_id,
                model=model,
                history_file=history_file,
                permission_mode=permission_mode,
            )
            reply = run_agent(
                text,
                context=context,
                callbacks=callbacks,
                tool_observer=observer,
                approval_handler=approval_handler,
                mode=mode,
                budget_observer=budget_observer,
            )
            self._check_cancel(active)
            # 预算耗尽不是正常 done：模型还想调用工具，但本轮不再继续。
            # 不自动重放；用户可换更大预算或缩小任务后重新发问。
            if budget.get("exhausted"):
                status = STATUS_PAUSED_BUDGET
                logger.info(
                    "Daemon turn paused on tool budget: session=%s turn=%s used=%s limit=%s",
                    active.session_id,
                    active.id,
                    budget.get("used"),
                    budget.get("limit"),
                )
            self._emit(active, protocol.EVENT_ASSISTANT_DONE, {"text": reply})
            usage = get_last_usage()
            if usage is not None:
                self._emit(active, protocol.EVENT_USAGE, usage)
        except TurnCancelled:
            status = "aborted"
        except Exception as exc:  # noqa: BLE001 - transport must outlive a failed turn
            status = "error"
            error_message = str(exc)
            logger.exception("Daemon turn failed: session=%s turn=%s", active.session_id, active.id)
            try:
                self.events.publish(
                    active.session_id,
                    active.id,
                    protocol.EVENT_ERROR,
                    {"message": error_message},
                )
            except Exception:
                logger.exception("Could not persist daemon turn error")
        finally:
            # turn.end is terminal bookkeeping and is emitted even after abort.
            data: dict[str, Any] = {
                "status": status,
                "reply": reply,
                "budget": {
                    "limit": int(budget.get("limit") or 0),
                    "used": int(budget.get("used") or 0),
                    "exhausted": bool(budget.get("exhausted")),
                },
            }
            if error_message:
                data["message"] = error_message
            try:
                # Persist the terminal status before announcing it so a client
                # reacting to turn.end always sees a settled snapshot.
                self.store.finish_turn(
                    active.id,
                    status,
                    reply=reply,
                    error=error_message,
                    tool_calls=int(budget.get("used") or 0),
                    tool_budget=int(budget.get("limit") or 0),
                    budget_exhausted=bool(budget.get("exhausted")),
                )
                self.events.publish(active.session_id, active.id, protocol.EVENT_TURN_END, data)
                # The session row changed (state version, updated_at, model,
                # permission mode): tell the client so its session list is not
                # stale.
                self._publish_session_updated(active, mode, model, permission_mode)
            finally:
                with self._state_lock:
                    if self._active.get(active.session_id) is active:
                        self._active.pop(active.session_id, None)
                lock.release()

    def clear_session_grants(self, session_id: str) -> None:
        """Drop in-memory and persisted ``allow_always`` grants for one session."""
        with self._state_lock:
            self._always_allowed.pop(session_id, None)
        self.store.clear_session_always_allowed(session_id)

    def _publish_session_updated(
        self,
        active: ActiveTurn,
        mode: str,
        model: str,
        permission_mode: str,
    ) -> None:
        """Publish the session summary so the client's session list stays fresh."""
        try:
            self.events.publish(
                active.session_id,
                active.id,
                protocol.EVENT_SESSION_UPDATED,
                {
                    "id": active.session_id,
                    "model": model,
                    "permissionMode": permission_mode,
                    "mode": mode,
                },
            )
        except Exception:  # noqa: BLE001 - bookkeeping must not break a turn
            logger.exception("Could not publish session.updated for %s", active.session_id)

    @staticmethod
    def _check_cancel(active: ActiveTurn) -> None:
        if active.cancel.is_set():
            raise TurnCancelled()

    def _tool_state(self, active: ActiveTurn, name: str, state: str) -> None:
        self._check_cancel(active)
        if state == "requested":
            self._emit(active, protocol.EVENT_TOOL_REQUESTED, {"name": name})
        # start/ok/error/end are emitted by the observer, which also has params/results.

    def _tool_event(self, active: ActiveTurn, event: str, payload: dict[str, Any]) -> None:
        self._check_cancel(active)
        if event == "tool_start":
            self._emit(active, protocol.EVENT_TOOL_START, dict(payload))
        elif event == "tool_end":
            data = dict(payload)
            result = payload.get("result") or {}
            ok = bool(result.get("ok")) if isinstance(result, dict) else False
            data["ok"] = ok
            if not ok and isinstance(result, dict):
                data["error"] = str(result.get("message") or "")
            self._emit(active, protocol.EVENT_TOOL_END, data)

    def _approval(
        self, active: ActiveTurn, name: str, params: dict[str, Any], denial: dict[str, Any]
    ) -> str:
        self._check_cancel(active)
        persistable = name not in _NEVER_PERSIST_ALWAYS
        with self._state_lock:
            if persistable and name in self._always_allowed.get(active.session_id, set()):
                return protocol.APPROVAL_ALLOW_ALWAYS
        # The in-memory cache is per process; the store keeps the decision so a
        # restarted daemon (or a fresh Runtime) does not re-prompt the user.
        if persistable and self.store.is_tool_always_allowed(active.session_id, name):
            with self._state_lock:
                self._always_allowed.setdefault(active.session_id, set()).add(name)
            return protocol.APPROVAL_ALLOW_ALWAYS
        approval_id = self.approvals.create(
            name,
            params,
            denial,
            session_id=active.session_id,
            turn_id=active.id,
        ).id
        self.store.create_approval(
            active.session_id,
            name,
            params,
            denial,
            turn_id=active.id,
            approval_id=approval_id,
        )
        risk = self._risk(name, params, denial)
        try:
            self._emit(
                active,
                protocol.EVENT_APPROVAL_REQUEST,
                {"id": approval_id, "tool": name, "params": params, "risk": risk},
            )
            decision = self.approvals.wait(approval_id, self.approval_timeout)
            # "Always" is downgraded to "once" for tools that must never be
            # remembered (run_shell): the user still approved this call, but
            # the next one asks again.
            stored_decision = decision
            if decision == protocol.APPROVAL_ALLOW_ALWAYS and not persistable:
                stored_decision = protocol.APPROVAL_ALLOW_ONCE
            self.store.resolve_approval(approval_id, stored_decision)
            if stored_decision == protocol.APPROVAL_ALLOW_ALWAYS:
                with self._state_lock:
                    self._always_allowed.setdefault(active.session_id, set()).add(name)
            self.events.publish(
                active.session_id,
                active.id,
                protocol.EVENT_APPROVAL_RESOLVED,
                {
                    "id": approval_id,
                    "decision": decision,
                    # False when the grant was downgraded (run_shell is never
                    # remembered): the client can tell the user that the next
                    # call will ask again.
                    "remembered": stored_decision == protocol.APPROVAL_ALLOW_ALWAYS,
                },
            )
            if active.cancel.is_set():
                raise TurnCancelled()
            return decision
        except BaseException:
            self.approvals.resolve(approval_id, protocol.APPROVAL_DENY)
            self.store.resolve_approval(approval_id, protocol.APPROVAL_DENY)
            raise

    @staticmethod
    def _risk(name: str, params: dict[str, Any], denial: dict[str, Any]) -> str:
        """Classify the approval risk for the client (cheap, tool based)."""
        declared = denial.get("risk") or denial.get("type")
        if isinstance(declared, str) and declared:
            return declared
        if name in _TOOL_RISK:
            return _TOOL_RISK[name]
        command = params.get("command")
        if name == "run_shell" and isinstance(command, str) and command.strip():
            return "high"
        return "confirmation"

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
