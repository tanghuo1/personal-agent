"""审批处理逻辑（由 :class:`daemon.runtime.Runtime` 经 :class:`RuntimeApprovalMixin` 混入）。"""

from __future__ import annotations

import logging
from typing import Any

from . import protocol
from .runtime_helpers import (
    ActiveTurn,
    TurnCancelled,
    _TOOL_RISK,
    release_unused_approval_token,
)

logger = logging.getLogger("daemon.runtime")


def _runtime_module():
    from . import runtime as _runtime

    return _runtime


class RuntimeApprovalMixin:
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
        approval_id: str | None = None
        store_created = False
        token_handed_back = False
        from tools import registry as registry_module

        park_enabled = False
        try:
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
            store_created = True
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
            if approval_id is not None:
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
            if approval_id is not None:
                self.approvals.resolve(approval_id, protocol.APPROVAL_DENY)
                if store_created:
                    self.store.resolve_approval(approval_id, protocol.APPROVAL_DENY)
            raise
        finally:
            if approval_id is not None:
                # 兜底清掉异常路径（如 create_approval 落库失败）残留的内存审批项。
                self.approvals.resolve(approval_id, protocol.APPROVAL_DENY)
                self.approvals._pending.pop(approval_id, None)
            # A8：拒绝/超时/转停放/异常时令牌未交回内核，立即丢弃绑定。
            if not token_handed_back:
                release_unused_approval_token(name, approval_token)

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
