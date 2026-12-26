"""第八轮 C1：助手起草草稿（``trigger="draft"``）的限额、停放与停放回调。

草稿与守卫停放的行存在同一张 ``parked_actions`` 表、同一套去重/预览/编辑/
批准流程（行 ``tool="mail_send"``）。草稿本身从不发信，只在用户批准后才由
现有 ``mail_send`` 执行路径发出。

限额（只针对 ``trigger='draft'`` 的 pending 行）：
- 同一作用域（优先按 ``schedule_id``，否则按 ``session_id``）最多 5 条；
- 全局 24 小时内最多 20 条（按 ``created_at`` 计）。

限额检查钩子由 ``park_action`` 在去重之后、INSERT 之前调用——同一 ``_SCHEMA_LOCK``
与同一事务内，抛 ``DraftLimitExceeded`` 直接回滚，不留下任何新行。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from . import parked as parked_store

logger = logging.getLogger("daemon.parked")

TRIGGER_DRAFT = parked_store.TRIGGER_DRAFT
DRAFT_SESSION_LIMIT = 5
DRAFT_DAILY_LIMIT = 20
DRAFT_WINDOW_SECONDS = 86400
DRAFT_LIMIT_CODE = "draft_limit"
DRAFT_PLACEHOLDER_SOURCE = {"tool": "session", "source": "tainted:unknown"}
DRAFT_OK_MESSAGE = "已存为待批准草稿，用户批准后才会发送"


class DraftLimitExceeded(RuntimeError):
    """草稿 pending 数已达限额；抛出后事务回滚，不落新行。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.code = DRAFT_LIMIT_CODE


def draft_taint_sources(denial: dict[str, Any] | None = None) -> list[dict[str, str]]:
    """取当前会话污染来源；污染为真但来源为空时写入占位来源（不得留空）。"""
    from tools import registry

    sources = parked_store._taint_sources_from(denial)
    if sources:
        return sources
    try:
        sources = parked_store._taint_sources_from(None)
        tainted = bool(registry.is_tainted())
    except Exception:  # noqa: BLE001
        tainted = True
    if not sources and tainted:
        return [dict(DRAFT_PLACEHOLDER_SOURCE)]
    return sources


def enforce_draft_limits(
    connection: Any,
    *,
    schedule_id: str | None,
    session_id: str | None,
    current: float,
) -> None:
    """在 ``park_action`` 的事务与锁内调用；超限时抛 ``DraftLimitExceeded``。"""
    if schedule_id:
        scope_row = connection.execute(
            "SELECT COUNT(*) AS n FROM parked_actions "
            "WHERE trigger = ? AND status = ? AND schedule_id = ?",
            (TRIGGER_DRAFT, parked_store.STATUS_PENDING, schedule_id),
        ).fetchone()
    elif session_id is not None:
        scope_row = connection.execute(
            "SELECT COUNT(*) AS n FROM parked_actions "
            "WHERE trigger = ? AND status = ? AND session_id = ?",
            (TRIGGER_DRAFT, parked_store.STATUS_PENDING, session_id),
        ).fetchone()
    else:
        scope_row = None
    scope_count = int(scope_row["n"]) if scope_row is not None else 0
    if scope_count >= DRAFT_SESSION_LIMIT:
        raise DraftLimitExceeded(
            f"草稿待批准数量已达上限（同一{'定时任务' if schedule_id else '会话'}最多 "
            f"{DRAFT_SESSION_LIMIT} 条待批准草稿），请等用户处理后再起草"
        )
    global_row = connection.execute(
        "SELECT COUNT(*) AS n FROM parked_actions "
        "WHERE trigger = ? AND status = ? AND created_at > ?",
        (TRIGGER_DRAFT, parked_store.STATUS_PENDING, current - DRAFT_WINDOW_SECONDS),
    ).fetchone()
    global_count = int(global_row["n"]) if global_row is not None else 0
    if global_count >= DRAFT_DAILY_LIMIT:
        raise DraftLimitExceeded(
            f"草稿待批准数量已达上限（24 小时内全局最多 {DRAFT_DAILY_LIMIT} 条），"
            "请等用户处理后再起草"
        )


def make_park_callback(owner: Any, active: Any):
    """构造 ``(tool, params, denial, reason, *, trigger=None, honor_toggle=True)`` 回调。

    把守卫停放逻辑从 ``runtime_turn.py`` 抽到这里，并支持草稿路径的
    ``trigger="draft"`` / ``honor_toggle=False``。
    """

    def park_callback(
        tool: str,
        params: dict[str, Any],
        denial: dict[str, Any],
        reason: str,
        *,
        trigger: str | None = None,
        honor_toggle: bool = True,
    ) -> dict[str, Any] | None:
        from tools import registry as registry_module

        owner._check_cancel(active)
        if trigger == TRIGGER_DRAFT or tool == "mail_draft":
            from tools.parked_scope import current_park_schedule_id

            schedule_id = current_park_schedule_id() or active.schedule_id
            try:
                row = parked_store.park_action(
                    "mail_send",
                    params,
                    session_id=active.session_id,
                    turn_id=active.id,
                    schedule_id=schedule_id,
                    trigger=TRIGGER_DRAFT,
                    denial=denial,
                    db_path=owner.store.db_path,
                    agent_schedule=bool(active.agent_schedule),
                    draft_limit=True,
                    taint_sources=draft_taint_sources(denial),
                )
            except DraftLimitExceeded as exc:
                return {
                    "ok": False,
                    "data": {"error_code": DRAFT_LIMIT_CODE, "side_effect_state": "none"},
                    "message": str(exc),
                }
            except Exception as exc:  # noqa: BLE001 - 起草失败按错误返回给模型
                logger.warning("草稿停放失败：%s", exc)
                return {
                    "ok": False,
                    "data": {"error_code": "draft_park_failed", "side_effect_state": "none"},
                    "message": f"草稿保存失败：{exc}",
                }
            from tools.briefing_tools import _masked_emails

            recipients = _masked_emails(row.get("params", {}).get("to"))
            return {
                "ok": True,
                "data": {
                    "parked_id": str(row.get("id") or ""),
                    "trigger": TRIGGER_DRAFT,
                    "recipients": recipients,
                    "message": DRAFT_OK_MESSAGE,
                },
                "message": DRAFT_OK_MESSAGE,
            }

        if tool not in registry_module.PARKABLE_TOOLS:
            return None
        if honor_toggle and not registry_module.park_unconfirmed_enabled():
            return None
        try:
            row = parked_store.park_action(
                tool,
                params,
                session_id=active.session_id,
                turn_id=active.id,
                schedule_id=active.schedule_id,
                trigger=trigger or parked_store.TRIGGER_GUARD,
                denial=denial,
                db_path=owner.store.db_path,
                agent_schedule=bool(active.agent_schedule),
            )
        except Exception as exc:  # noqa: BLE001 - 停放失败回退原守卫拒绝
            logger.warning(
                "守卫拦截转存待批准失败 name=%s reason=%s：%s", tool, reason, exc
            )
            if active.agent_schedule and registry_module.park_unconfirmed_enabled():
                owner._notify_agent_schedule_unparked(active, tool, timed_out=False)
            return None
        return parked_store.parked_result(row)

    return park_callback


def park_guard_callback(
    owner: Any,
    active: Any,
    name: str,
    params: dict[str, Any],
    denial: dict[str, Any],
    reason: str,
    *,
    trigger: str | None = None,
    honor_toggle: bool = True,
) -> dict[str, Any] | None:
    """``RuntimeTurnMixin._park_guard`` 的委托实现（从 runtime_turn.py 抽出控制行数）。"""
    return make_park_callback(owner, active)(
        name, params, denial, reason, trigger=trigger, honor_toggle=honor_toggle
    )
