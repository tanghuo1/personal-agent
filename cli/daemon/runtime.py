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
from agent.graph import run_agent
from agent.llm import StreamCallbacks, get_last_usage
from tools import patch_tool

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

# Cheap risk classification shown to the client with the approval request.
_TOOL_RISK: dict[str, str] = {
    "run_shell": "high",
    "write_file": "medium",
    "edit_file": "medium",
}


def _approval_preview(name: str, params: dict[str, Any]) -> dict[str, Any] | None:
    """Build a bounded, read-only preview for reviewable approvals.

    Only apply_patch has a normalized preview today; any failure is non-fatal
    because the client can always fall back to the raw params.
    """
    if name != patch_tool.ACTION_APPLY_PATCH:
        return None
    try:
        return patch_tool.approval_preview(params)
    except Exception:  # noqa: BLE001 - preview must never block an approval
        logger.warning("生成 %s 审批预览失败", name, exc_info=True)
        return None


def validate_session_id(session_id: str) -> str:
    """Reject empty, traversal, reserved-device, and overlong session ids."""
    if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id):
        raise ValueError("sessionId must match ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
    if session_id.lower() in _RESERVED_SESSION_IDS:
        raise ValueError("sessionId is a reserved Windows device name")
    return session_id


class BusyError(RuntimeError):
    pass


class RequestConflictError(RuntimeError):
    """A requestId was reused with a different request payload.

    Only an exact resend of the same prompt/mode/model/permission may be
    answered with the existing turn. Anything else is a client bug: returning
    the old run would silently discard the new prompt, so the transport
    rejects the receipt and reports ``request_id_reused`` (HTTP-equivalent
    409) instead.
    """

    code = protocol.ERROR_REQUEST_ID_REUSED
    status_code = 409

    def __init__(self, session_id: str, request_id: str) -> None:
        super().__init__(
            f"requestId {request_id!r} was already used with a different payload"
        )
        self.session_id = session_id
        self.request_id = request_id


def request_fingerprint(
    text: str,
    *,
    mode: str = "normal",
    model: str | None = None,
    permission_mode: str | None = None,
) -> str:
    """Normalized JSON identifying the payload behind a requestId.

    The *requested* fields are hashed (not resolved defaults), so prefixing a
    request with a version keeps future fingerprint changes distinguishable.
    Turns persisted before this column existed keep ``NULL`` and are matched
    by requestId alone (see ``Runtime._existing_turn``).
    """
    return json.dumps(
        {
            "version": 1,
            "prompt": text,
            "mode": mode,
            "model": model,
            "permission": permission_mode,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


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
        """Drop persisted legacy ``allow_always`` grants for one session."""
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
    ) -> str | dict[str, Any]:
        self._check_cancel(active)
        # Every call needs a fresh decision. ``allow_always`` is not a
        # supported grant any more, so there is nothing to reuse or read.
        preview = _approval_preview(name, params)
        # The one-time approval token stays server-side: it is returned to the
        # kernel's trusted approval context on allow, never published to the
        # client snapshot/event or stored in model-visible params.
        approval_token: str | None = None
        client_preview: dict[str, Any] | None = None
        if isinstance(preview, dict):
            candidate = preview.get("approvalToken")
            if isinstance(candidate, str) and candidate:
                approval_token = candidate
            client_preview = {
                key: value
                for key, value in preview.items()
                if key != "approvalToken"
            }
        approval_id = self.approvals.create(
            name,
            params,
            denial,
            session_id=active.session_id,
            turn_id=active.id,
            preview=client_preview,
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
        request_data: dict[str, Any] = {
            "id": approval_id,
            "tool": name,
            "params": params,
            "risk": risk,
        }
        if client_preview is not None:
            request_data["preview"] = client_preview
        try:
            self._emit(
                active,
                protocol.EVENT_APPROVAL_REQUEST,
                request_data,
            )
            decision = protocol.effective_approval_decision(
                self.approvals.wait(approval_id, self.approval_timeout)
            )
            # The effective grant is a single call; the row is persisted as
            # ``allow_once`` and can never be reused by a later call.
            self.store.resolve_approval(approval_id, decision)
            self.events.publish(
                active.session_id,
                active.id,
                protocol.EVENT_APPROVAL_RESOLVED,
                {
                    "id": approval_id,
                    "decision": decision,
                    # No approval is remembered: the next call asks again.
                    "remembered": False,
                },
            )
            if active.cancel.is_set():
                raise TurnCancelled()
            if decision == protocol.APPROVAL_ALLOW_ONCE and approval_token:
                # Hand the token back only to the kernel's trusted approval
                # context; it never travels to the client or tool params.
                return {"decision": decision, "approvalToken": approval_token}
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
