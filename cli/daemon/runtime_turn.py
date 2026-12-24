"""Runtime 回合执行、工具事件与审批处理（由 :class:`daemon.runtime.Runtime` 混入）。"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any

from agent.config import get_settings
from agent.context import TurnContext
from agent.llm import StreamCallbacks

from . import protocol
from .runtime_helpers import (
    STATUS_EMPTY_REPLY,
    ActiveTurn,
    TurnCancelled,
    _TOOL_RISK,
    _model_error_code,
    release_unused_approval_token,
)
from .snapshot_guard import SnapshotDecision, SnapshotGuard
from .store import STATUS_PAUSED_BUDGET

logger = logging.getLogger("daemon.runtime")


def _runtime_module():
    from . import runtime as _runtime

    return _runtime


class RuntimeTurnMixin:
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
            round_text, resume_force_tools, resume_tainted, resume_sources = (
                self._apply_pending_resume_state(active.session_id, text)
            )
            # A5：同一任务内的 tainted 状态跨自动续跑轮继承；用户主动发起的
            # 新消息仍从 False 开始（断点续做除外，用断点里的值，老数据按 True）。
            next_tainted = bool(resume_tainted)
            next_taint_sources = list(resume_sources)
            # C2：会话级污染状态变化时通知客户端（新用户回合从 False 开始 → 清徽标）。
            self._publish_session_taint(active, next_tainted, next_taint_sources)
            while True:
                # 用户 abort 后必须立刻停，不允许再开下一轮。
                self._check_cancel(active)
                round_index += 1
                budget = {"limit": round_limit, "used": 0, "exhausted": False}
                budget_observer = lambda info, _budget=budget: _budget.update(info)  # noqa: E731
                # A5：记录本轮最终的 tainted，供下一自动续跑轮作为初值。
                taint_state = {
                    "tainted": next_tainted,
                    "sources": list(next_taint_sources),
                }
                taint_observer = lambda value, _state=taint_state: _state.update(  # noqa: E731
                    {"tainted": bool(value)}
                )
                taint_sources_observer = (  # noqa: E731
                    lambda sources, _state=taint_state: _state.update(
                        {"sources": list(sources or [])}
                    )
                )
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
                from tools import registry as registry_module

                park_callback = lambda tool, params, denial, reason: self._park_guard(  # noqa: E731
                    active, tool, params, denial, reason
                )
                with registry_module.park_unconfirmed_scope(park_callback):
                    reply = _runtime_module().run_agent(
                        round_text,
                        context=context,
                        callbacks=callbacks,
                        tool_observer=observer,
                        approval_handler=approval_handler,
                        mode=mode,
                        budget_observer=budget_observer,
                        tainted=next_tainted,
                        taint_observer=taint_observer,
                        taint_sources=next_taint_sources,
                        taint_sources_observer=taint_sources_observer,
                        **agent_extra,
                    )
                self._check_cancel(active)
                round_tainted = bool(taint_state.get("tainted", next_tainted))
                round_sources = list(taint_state.get("sources") or [])
                next_tainted = round_tainted
                next_taint_sources = round_sources
                self._publish_session_taint(active, round_tainted, round_sources)
                round_used = max(0, int(budget.get("used") or 0))
                task_used += round_used
                empty_reply = _runtime_module().pop_last_empty_reply()
                if budget.get("exhausted"):
                    pending = budget.get("pending")
                    if isinstance(pending, dict):
                        # A5：断点里记录本轮最终污染状态，F7「继续」时作为初值。
                        last_pending = {
                            **pending,
                            "tainted": round_tainted,
                            "taint_sources": list(round_sources),
                        }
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
            usage = _runtime_module().get_last_usage()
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


    def _publish_session_taint(
        self,
        active: ActiveTurn,
        tainted: bool,
        sources: list[dict[str, str]] | None,
    ) -> None:
        """C2：tainted 或来源变化时推送 ``session.tainted`` 事件。"""
        normalized = [
            {"tool": str(item.get("tool") or ""), "source": str(item.get("source") or "")}
            for item in list(sources or [])[-10:]
            if isinstance(item, dict) and item.get("source")
        ]
        state = {
            "tainted": bool(tainted),
            "sources": normalized if tainted else [],
        }
        with self._state_lock:
            previous = self._session_taint.get(active.session_id)
            if previous == state:
                return
            self._session_taint[active.session_id] = state
            if previous is None and not state["tainted"]:
                # 初始 False 不算变化，不推送。
                return
        try:
            self.events.publish(
                active.session_id,
                active.id,
                protocol.EVENT_SESSION_TAINTED,
                state,
            )
        except Exception:  # noqa: BLE001 - bookkeeping must not break a turn
            logger.exception(
                "Could not publish session.tainted for %s", active.session_id
            )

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
            if "params" in data:
                from .redaction import redact_params

                data["params"] = redact_params(data["params"])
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
            # A2：发给客户端并落库的 tool.end 结果/错误也要打码（run_shell 的结果
            # 回显命令原文，失败信息也含命令）。用 redact_params 生成新对象，
            # 不改 payload["result"]——那是模型看到的那份。
            from .redaction import redact_params

            if "result" in data:
                data["result"] = redact_params(data["result"])
            if "error" in data:
                data["error"] = redact_params(data["error"])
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
        preview = _runtime_module()._approval_preview(name, params)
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
        from tools import registry as registry_module

        park_enabled = registry_module.park_unconfirmed_enabled()
        if active.agent_schedule and (
            name not in registry_module.PARKABLE_TOOLS or not park_enabled
        ):
            self._notify_agent_schedule_approval(active, name)
        risk = self._risk(name, params, denial)
        from .redaction import redact_params

        request_data: dict[str, Any] = {
            "id": approval_id,
            "tool": name,
            "params": redact_params(params),
            "risk": risk,
        }
        request_data.update(self._approval_denial_fields(denial))
        if client_preview is not None:
            request_data["preview"] = client_preview
        token_handed_back = False
        try:
            self._emit(
                active,
                protocol.EVENT_APPROVAL_REQUEST,
                request_data,
            )
            raw_decision, timed_out = self.approvals.wait_detailed(
                approval_id, self.approval_timeout
            )
            decision = protocol.effective_approval_decision(raw_decision)
            # C1：白名单工具在 ask 审批超时且设置开启时转存待批准操作。
            parked_row: dict[str, Any] | None = None
            if (
                timed_out
                and decision == protocol.APPROVAL_DENY
                and not active.cancel.is_set()
                and name in registry_module.PARKABLE_TOOLS
                and park_enabled
            ):
                try:
                    from . import parked as parked_store

                    parked_row = parked_store.park_action(
                        name,
                        params,
                        session_id=active.session_id,
                        turn_id=active.id,
                        schedule_id=active.schedule_id,
                        trigger=parked_store.TRIGGER_TIMEOUT,
                        denial=denial,
                        db_path=self.store.db_path,
                        agent_schedule=bool(active.agent_schedule),
                    )
                except Exception as exc:  # noqa: BLE001 - 停放失败按原拒绝处理
                    logger.warning("审批超时转存待批准失败 name=%s：%s", name, exc)
                    parked_row = None
                if parked_row is None and active.agent_schedule:
                    self._notify_agent_schedule_unparked(active, name, timed_out=True)
            # The effective grant is a single call; the row is persisted as
            # ``allow_once`` and can never be reused by a later call.
            self.store.resolve_approval(approval_id, decision)
            resolved_data: dict[str, Any] = {
                "id": approval_id,
                "decision": decision,
                # No approval is remembered: the next call asks again.
                "remembered": False,
            }
            if parked_row is not None:
                resolved_data["parked"] = True
                resolved_data["parkedId"] = parked_row["id"]
            self.events.publish(
                active.session_id,
                active.id,
                protocol.EVENT_APPROVAL_RESOLVED,
                resolved_data,
            )
            if active.cancel.is_set():
                raise TurnCancelled()
            if parked_row is not None:
                from . import parked as parked_store

                return {
                    "decision": "parked",
                    "parkedId": parked_row["id"],
                    "parkedResult": parked_store.parked_result(parked_row),
                }
            if decision == protocol.APPROVAL_ALLOW_ONCE and approval_token:
                # Hand the token back only to the kernel's trusted approval
                # context; it never travels to the client or tool params.
                token_handed_back = True
                return {"decision": decision, "approvalToken": approval_token}
            return decision
        except BaseException:
            self.approvals.resolve(approval_id, protocol.APPROVAL_DENY)
            self.store.resolve_approval(approval_id, protocol.APPROVAL_DENY)
            raise
        finally:  # A8：拒绝/超时/转停放/异常时令牌未交回内核，立即丢弃绑定。
            if not token_handed_back:
                release_unused_approval_token(name, approval_token)

    def _park_guard(
        self,
        active: ActiveTurn,
        name: str,
        params: dict[str, Any],
        denial: dict[str, Any],
        reason: str,
    ) -> dict[str, Any] | None:
        """C1：auto 守卫 needs_confirmation（tainted/unknown_recipient）时停放。"""
        self._check_cancel(active)
        from tools import registry as registry_module

        if name not in registry_module.PARKABLE_TOOLS:
            return None
        if not registry_module.park_unconfirmed_enabled():
            return None
        try:
            from . import parked as parked_store

            row = parked_store.park_action(
                name,
                params,
                session_id=active.session_id,
                turn_id=active.id,
                schedule_id=active.schedule_id,
                trigger=parked_store.TRIGGER_GUARD,
                denial=denial,
                db_path=self.store.db_path,
                agent_schedule=bool(active.agent_schedule),
            )
        except Exception as exc:  # noqa: BLE001 - 停放失败回退原守卫拒绝
            logger.warning(
                "守卫拦截转存待批准失败 name=%s reason=%s：%s",
                name,
                reason,
                exc,
            )
            if active.agent_schedule and registry_module.park_unconfirmed_enabled():
                self._notify_agent_schedule_unparked(active, name, timed_out=False)
            return None
        return parked_store.parked_result(row)

    @staticmethod
    def _approval_denial_fields(denial: dict[str, Any]) -> dict[str, Any]:
        """C2：从守卫拒绝结果提取能力标签、污染来源与确认原因。"""
        data = denial.get("data") if isinstance(denial, dict) else None
        if not isinstance(data, dict):
            return {}
        fields: dict[str, Any] = {}
        capabilities = data.get("capabilities")
        if isinstance(capabilities, list):
            fields["capabilities"] = [str(item) for item in capabilities]
        sources = data.get("taint_sources")
        if isinstance(sources, list):
            fields["taintSources"] = [
                {"tool": str(item.get("tool") or ""), "source": str(item.get("source") or "")}
                for item in sources
                if isinstance(item, dict) and item.get("source")
            ]
        reason = data.get("reason")
        if not reason and data.get("permission_blocked") == "dangerous_command":
            reason = "dangerous_command"
        if not reason and data.get("permission_mode") == "ask":
            reason = "ask"
        if isinstance(reason, str) and reason:
            fields["reason"] = reason
        return fields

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
    def _notify_agent_schedule_unparked(active: ActiveTurn, tool: str, *, timed_out: bool) -> None:
        """R18：助手定时任务停放失败时补发通知（操作未执行）。"""
        try:
            from . import notifications as notifications_store

            body = (
                "定时任务需要确认：审批超时，未能存为待批准，操作未执行"
                if timed_out
                else "定时任务需要确认：未能存为待批准，操作未执行"
            )
            notifications_store.add_notification(
                "定时任务需要确认", body, "approval", active.session_id,
                schedule_id=active.schedule_id,
            )
        except Exception as exc:  # noqa: BLE001 - 通知失败不能阻塞审批
            logger.warning("定时任务停放失败通知写入失败（session=%s tool=%s）：%s",
                           active.session_id, tool, exc)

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

