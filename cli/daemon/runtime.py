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

# ``agent.llm`` 把连接/超时/鉴权异常都转成固定兜底文案返回（异常不会冒泡到
# 调用方），所以 daemon 只能按这些文案识别“本轮其实失败了”，避免把错误
# 回复当成正常 done 展示给用户。文案来自 agent.llm，不在此处另写字面量。
_MODEL_ERROR_CODES: dict[str, str] = {
    GENERIC_ERROR_MESSAGE: "model_unavailable",
    GATEWAY_ERROR_MESSAGE: "model_unavailable",
    AUTH_ERROR_MESSAGE: "model_unavailable",
    TIMEOUT_ERROR_MESSAGE: "model_timeout",
}


def _model_error_code(reply: str) -> str | None:
    """识别模型失败兜底文案并返回 error_code；正常回复返回 ``None``。"""
    return _MODEL_ERROR_CODES.get((reply or "").strip())


#: 终态：模型重试后仍没有输出任何内容（不是 done，也不是预算暂停）。
STATUS_EMPTY_REPLY = "empty_reply"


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

    apply_patch 与 F6 的 browser_click/browser_fill 有规范化预览；任何失败都
    不阻断审批流程（客户端可回退到原始参数，浏览器预览绝不解析 value_secret）。
    """
    if name == patch_tool.ACTION_APPLY_PATCH:
        try:
            return patch_tool.approval_preview(params)
        except Exception:  # noqa: BLE001 - preview must never block an approval
            logger.warning("生成 %s 审批预览失败", name, exc_info=True)
            return None
    if name in ("browser_click", "browser_fill"):
        try:
            from tools import browser_tool

            return browser_tool.approval_preview(name, params)
        except Exception:  # noqa: BLE001 - preview must never block an approval
            logger.warning("生成 %s 审批预览失败", name, exc_info=True)
            return None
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
    # R18：由助手创建的定时任务触发的回合。强制 ask 模式并在需要确认时
    # 把工具调用送入审批队列、写一条通知。
    schedule_id: str | None = None
    agent_schedule: bool = False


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

    def _apply_pending_resume_with_tools(
        self, session_id: str, text: str
    ) -> tuple[str, list[str]]:
        """续做时返回（并入断点的输入，必须重新审批的工具名）。"""
        if not self._is_resume_prompt(text):
            return text, []
        try:
            pending = self.store.get_session_pending(session_id)
        except Exception:  # noqa: BLE001 - 读断点失败不得阻断本轮
            logger.exception("Could not read session pending for %s", session_id)
            return text, []
        if not pending:
            return text, []
        return (
            self._with_pending_context(
                text,
                pending,
                header="上一轮中断点，请从这里接着做，不要从头重新规划",
            ),
            self._pending_force_tools(pending),
        )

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
        error_code: str | None = None
        empty_reply: dict[str, Any] | None = None
        settings = get_settings()
        round_limit = max(0, int(settings.tool_call_limit))
        task_budget = max(0, int(settings.task_tool_budget))
        task_timeout = max(0.0, float(settings.task_timeout))
        # B06：单轮工具预算。默认值保证即使 run_agent 被替换（测试/嵌入）
        # 也能在 run 记录里看到配置上限；真实运行由预算观察者回填。
        budget: dict[str, Any] = {
            "limit": round_limit,
            "used": 0,
            "exhausted": False,
        }
        task_used = 0
        round_index = 0
        last_pending: dict[str, Any] | None = None
        # P2-2：整个任务（含自动续跑轮次）共用一个快照守卫，每轮最多建 1 个。
        snapshot_guard = SnapshotGuard()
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
        observer = lambda event, payload: self._tool_event(  # noqa: E731
            active, event, payload, guard=snapshot_guard
        )
        approval_handler = lambda name, params, denial: self._approval(  # noqa: E731
            active, name, params, denial
        )
        try:
            context = TurnContext(
                session_id=active.session_id,
                model=model,
                history_file=history_file,
                permission_mode=permission_mode,
                turn_id=active.id,
            )
            task_started = time.monotonic()
            # P0-2 ③：用户手动「继续」时先注入历史断点；后续轮次的上下文
            # 由上一轮真实的 pending 自动构造（见循环内）。
            # F7：崩溃恢复断点里标记的高危工具续做时必须重新审批。
            round_text, resume_force_tools = self._apply_pending_resume_with_tools(
                active.session_id, text
            )
            while True:
                # 用户 abort 后必须立刻停，不允许再开下一轮。
                self._check_cancel(active)
                round_index += 1
                budget = {"limit": round_limit, "used": 0, "exhausted": False}
                budget_observer = lambda info, _budget=budget: _budget.update(info)  # noqa: E731
                self._emit(
                    active,
                    protocol.EVENT_TURN_START,
                    {
                        "requestId": active.request_id,
                        "sessionId": active.session_id,
                        "text": round_text,
                        "mode": mode,
                        "toolBudget": round_limit,
                        "subRound": round_index,
                    },
                )
                # L7：达到用量上限时在对话入口直接返回可读提示，不调用模型。
                try:
                    from agent import usage_limits

                    blocked = usage_limits.check_before_chat()
                except Exception:  # noqa: BLE001 - 用量检查失败不阻止对话
                    blocked = None
                if blocked:
                    reply = blocked
                    status = "done"
                    break
                agent_extra: dict[str, Any] = {}
                if resume_force_tools:
                    agent_extra["force_approval_tools"] = list(resume_force_tools)
                reply = run_agent(
                    round_text,
                    context=context,
                    callbacks=callbacks,
                    tool_observer=observer,
                    approval_handler=approval_handler,
                    mode=mode,
                    budget_observer=budget_observer,
                    **agent_extra,
                )
                self._check_cancel(active)
                round_used = max(0, int(budget.get("used") or 0))
                task_used += round_used
                empty_reply = pop_last_empty_reply()
                if budget.get("exhausted"):
                    pending = budget.get("pending")
                    if isinstance(pending, dict):
                        last_pending = pending
                    elapsed = time.monotonic() - task_started
                    # 任务级额度：总工具调用量与总时长都没超时才自动续跑。
                    can_continue = (
                        round_used > 0
                        and task_budget > 0
                        and task_used < task_budget
                        and (task_timeout <= 0 or elapsed < task_timeout)
                    )
                    if can_continue:
                        logger.info(
                            "Daemon turn continuing on task budget: session=%s "
                            "turn=%s round=%s used=%s/%s",
                            active.session_id,
                            active.id,
                            round_index + 1,
                            task_used,
                            task_budget,
                        )
                        # 同一 turnId 内续跑：客户端据 turn.continuing 更新进度提示。
                        self._emit(
                            active,
                            protocol.EVENT_TURN_CONTINUING,
                            {
                                "round": round_index + 1,
                                "used": task_used,
                                "limit": task_budget,
                            },
                        )
                        round_text = self._with_pending_context(
                            text,
                            last_pending,
                            header=(
                                "自动续跑：上一轮工具预算已用尽，"
                                "请从这里接着做，不要从头重新规划"
                            ),
                        )
                        continue
                    status = STATUS_PAUSED_BUDGET
                    logger.info(
                        "Daemon turn paused on task tool budget: session=%s "
                        "turn=%s rounds=%s used=%s/%s elapsed=%.1fs",
                        active.session_id,
                        active.id,
                        round_index,
                        task_used,
                        task_budget,
                        elapsed,
                    )
                    # P0-2：持久化断点，供用户手动说「继续」时续做。
                    self._save_pending(active.session_id, last_pending)
                    break
                if empty_reply is not None:
                    # 模型沉默且预算没用完：独立终态 empty_reply，绝不能配 done。
                    status = STATUS_EMPTY_REPLY
                    logger.warning(
                        "Daemon turn ended with empty reply: session=%s turn=%s completed=%d",
                        active.session_id,
                        active.id,
                        len(empty_reply.get("completed_steps") or []),
                    )
                    break
                # 模型层失败（网关不可达 / 超时 / 鉴权失败）时 llm.chat 返回
                # 可读兜底文案而不是抛异常；这里识别出来，turn.end 必须是 error。
                detected_error = _model_error_code(reply)
                if detected_error is not None:
                    status = "error"
                    error_code = detected_error
                    error_message = reply
                    logger.warning(
                        "Daemon turn failed in model layer: session=%s turn=%s code=%s",
                        active.session_id,
                        active.id,
                        error_code,
                    )
                    break
                status = "done"
                break
            self._emit(active, protocol.EVENT_ASSISTANT_DONE, {"text": reply})
            usage = get_last_usage()
            if usage is not None:
                self._emit(active, protocol.EVENT_USAGE, usage)
        except TurnCancelled:
            status = "aborted"
            logger.info(
                "Daemon turn aborted by user: session=%s turn=%s",
                active.session_id,
                active.id,
            )
        except Exception as exc:  # noqa: BLE001 - transport must outlive a failed turn
            status = "error"
            error_code = "internal"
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
            # 单轮上限以最后一轮预算观察者回填值为准（真实运行等于配置值；
            # 测试/嵌入可能显式报告不同值），累计调用量用任务级 task_used。
            last_limit = int(budget.get("limit") or round_limit)
            data: dict[str, Any] = {
                "status": status,
                "reply": reply,
                "budget": {
                    "limit": last_limit,
                    "used": task_used,
                    "exhausted": status == STATUS_PAUSED_BUDGET,
                },
            }
            # P0-2：只有任务真正暂停时才附带结构化进度；自动续跑的中间轮
            # 不对外暴露 pending（客户端看到的是同一个 turn，仍在进行中）。
            pending_progress = (
                last_pending if status == STATUS_PAUSED_BUDGET else None
            )
            if pending_progress:
                data["pending"] = pending_progress
            if empty_reply is not None:
                # 空回复终态：带上真实完成步骤与可重试提示，客户端不必猜。
                data["completed_steps"] = list(
                    empty_reply.get("completed_steps") or []
                )
                data["hint"] = str(empty_reply.get("hint") or "")
            if error_code:
                data["error_code"] = error_code
            if error_message:
                data["message"] = error_message
            # 只有正常完成的轮次清断点；error / aborted 保留最后已知断点，
            # 用户说「继续」时仍能接上。paused_budget 已在上面写入新断点。
            if status == "done":
                try:
                    self.store.set_session_pending(active.session_id, None)
                except Exception:  # noqa: BLE001 - bookkeeping 不得破坏结束
                    logger.exception(
                        "Could not clear session pending for %s", active.session_id
                    )
            released = False

            def _settle() -> None:
                """把会话从忙碌状态摘掉并放锁（幂等，可重复调用）。"""
                nonlocal released
                with self._state_lock:
                    if self._active.get(active.session_id) is active:
                        self._active.pop(active.session_id, None)
                if not released:
                    released = True
                    lock.release()

            try:
                # Persist the terminal status before announcing it so a client
                # reacting to turn.end always sees a settled snapshot.
                self.store.finish_turn(
                    active.id,
                    status,
                    reply=reply,
                    error=error_message,
                    tool_calls=task_used,
                    tool_budget=last_limit,
                    budget_exhausted=status == STATUS_PAUSED_BUDGET,
                )
                # 先放锁、摘掉忙碌标记，再广播 turn.end：客户端收到 turn.end
                # 立刻发「继续」时不能再撞上 BusyError（Session already has an
                # active turn）。
                _settle()
                self.events.publish(active.session_id, active.id, protocol.EVENT_TURN_END, data)
                # The session row changed (state version, updated_at, model,
                # permission mode): tell the client so its session list is not
                # stale.
                self._publish_session_updated(active, mode, model, permission_mode)
            finally:
                _settle()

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

    def _tool_event(
        self,
        active: ActiveTurn,
        event: str,
        payload: dict[str, Any],
        *,
        guard: SnapshotGuard | None = None,
    ) -> None:
        self._check_cancel(active)
        if event == "tool_start":
            data = dict(payload)
            # P2-2：工具真正执行前判定破坏性操作，命中即建自动检查点。
            # 快照失败只记 warning，工具照常执行。
            if guard is not None:
                params = payload.get("params")
                decision = guard.on_tool_start(
                    str(payload.get("name") or ""),
                    params if isinstance(params, dict) else {},
                    payload.get("callId"),
                )
                if decision is not None:
                    checkpoint = self._create_auto_checkpoint(active, decision)
                    if checkpoint is not None:
                        data["checkpoint"] = checkpoint
                        guard.remember_checkpoint(
                            payload.get("callId"), checkpoint
                        )
            self._emit(active, protocol.EVENT_TOOL_START, data)
        elif event == "tool_end":
            data = dict(payload)
            result = payload.get("result")
            ok = bool(result.get("ok")) if isinstance(result, dict) else False
            data["ok"] = ok
            if not ok and isinstance(result, dict):
                data["error"] = str(result.get("message") or "")
            # 把已建快照的提示写进真实工具结果：模型下一轮据此告诉用户
            # 「已建快照 xxx，可回滚」。
            if guard is not None:
                checkpoint = guard.pop_checkpoint(payload.get("callId"))
                if checkpoint is not None and isinstance(result, dict):
                    self._attach_checkpoint_hint(result, checkpoint)
                    data["checkpoint"] = checkpoint
            self._emit(active, protocol.EVENT_TOOL_END, data)

    def _create_auto_checkpoint(
        self, active: ActiveTurn, decision: SnapshotDecision
    ) -> dict[str, Any] | None:
        """创建自动检查点；任何失败都只记 warning，绝不阻断工具执行。"""
        try:
            checkpoint = self.store.create_checkpoint(
                active.session_id, decision.label
            )
        except Exception:  # noqa: BLE001 - 快照失败不得变成阻断
            logger.warning(
                "自动快照创建失败（工具照常执行）：session=%s label=%s",
                active.session_id,
                decision.label,
                exc_info=True,
            )
            return None
        if not isinstance(checkpoint, dict) or not checkpoint.get("id"):
            logger.warning(
                "自动快照未返回有效检查点（工具照常执行）：session=%s label=%s",
                active.session_id,
                decision.label,
            )
            return None
        return {
            "id": str(checkpoint.get("id")),
            "label": str(checkpoint.get("label") or decision.label),
            "createdAt": checkpoint.get("createdAt"),
            "reason": decision.reason,
        }

    @staticmethod
    def _attach_checkpoint_hint(
        result: dict[str, Any], checkpoint: dict[str, Any]
    ) -> None:
        """把快照摘要与可回滚提示写进工具结果（模型可见）。"""
        notice = (
            f"已自动创建快照「{checkpoint.get('label')}」"
            f"（检查点 {checkpoint.get('id')}），如需回滚可恢复该检查点。"
        )
        data = result.get("data")
        data = dict(data) if isinstance(data, dict) else {}
        data["checkpoint"] = dict(checkpoint)
        data["checkpoint_notice"] = notice
        result["data"] = data
        message = result.get("message")
        result["message"] = f"{message}\n{notice}" if message else notice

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
        if active.agent_schedule:
            self._notify_agent_schedule_approval(active, name)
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
    def _notify_agent_schedule_approval(active: ActiveTurn, tool: str) -> None:
        """R18：由助手创建的定时任务需要确认时写一条通知。"""
        try:
            from . import notifications as notifications_store

            notifications_store.add_notification(
                "定时任务需要确认",
                f"由助手创建的定时任务请求执行 {tool}，已进入审批队列，等待你的确认。",
                "approval",
                active.session_id,
                schedule_id=active.schedule_id,
            )
        except Exception as exc:  # noqa: BLE001 - 通知失败不能阻塞审批
            logger.warning(
                "定时任务审批通知写入失败（session=%s）：%s",
                active.session_id,
                exc,
            )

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
