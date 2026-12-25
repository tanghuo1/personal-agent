"""C2/A2：日程冲突审批预览构造与停放预览刷新（从 approval_previews 拆出以控行数）。"""
from __future__ import annotations

import time
from typing import Any

CONFLICT_PARTIAL_NOTE = "重复规则过于频繁或无法展开，只检查了部分时间"
PARKED_LIST_CONFLICT_BUDGET_S = 1.0


def _redact(value: Any) -> str:
    if not isinstance(value, str) or not value:
        return ""
    try:
        from agent.logging_setup import redact_text

        return redact_text(value)
    except Exception:  # noqa: BLE001 - 脱敏不可用时不影响审批预览
        return value


def _mark_conflict_preview_truncated(conflicts: Any) -> dict[str, Any]:
    base = dict(conflicts) if isinstance(conflicts, dict) else {}
    events = base.get("events")
    base["count"] = int(
        base.get("count") or (len(events) if isinstance(events, list) else 0)
    )
    base["events"] = events if isinstance(events, list) else []
    base["note"] = CONFLICT_PARTIAL_NOTE
    base["truncated"] = True
    return base


def _conflict_preview(items: Any, truncated: bool = False) -> dict[str, Any]:
    """C2：冲突列表 → 预览字段（标题与时间统一打码，不带 id/uid）。"""
    events: list[dict[str, Any]] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        events.append(
            {
                "title": _redact(str(item.get("title") or "")),
                "start": _redact(str(item.get("start") or "")),
                "end": _redact(str(item.get("end") or "")),
                "allDay": bool(item.get("all_day", False)),
                "source": str(item.get("source") or ""),
            }
        )
    note = CONFLICT_PARTIAL_NOTE if truncated else "按未来 90 天计算"
    result: dict[str, Any] = {"count": len(events), "events": events, "note": note}
    if truncated:
        result["truncated"] = True
    return result


def _calendar_add_conflicts(
    params: dict[str, Any], *, deadline: float | None = None
) -> dict[str, Any]:
    try:
        from . import _calendar_conflicts

        items, truncated = _calendar_conflicts.calendar_add_conflicts_with_status(
            params, deadline=deadline
        )
        return _conflict_preview(items, truncated)
    except Exception:  # noqa: BLE001 - 冲突查询失败不影响审批预览
        return {"count": 0, "events": []}


def _invite_conflicts(
    snapshot: dict[str, Any], *, deadline: float | None = None
) -> dict[str, Any]:
    try:
        from . import _calendar_conflicts

        raw_events = snapshot.get("events")
        items, truncated = _calendar_conflicts.invite_conflicts_with_status(
            raw_events if isinstance(raw_events, list) else [],
            deadline=deadline,
        )
        return _conflict_preview(items, truncated)
    except Exception:  # noqa: BLE001 - 冲突查询失败不影响审批预览
        return {"count": 0, "events": []}


def refresh_parked_conflicts(
    name: str,
    preview: dict[str, Any],
    *,
    params: dict[str, Any],
    snapshot: dict[str, Any] | None = None,
    deadline: float | None = None,
) -> dict[str, Any]:
    """C2：显示待批准预览时按当前日历现算冲突（只改返回值，不写回数据库）。

    传入 ``deadline``（monotonic 时间戳）用于 ``list_parked`` 的 1 s 列表总预算：
    到期后不再展开，沿用已存预览并标 ``truncated``。
    """
    if not isinstance(preview, dict):
        return preview
    if name not in ("calendar_add", "calendar_accept_invite"):
        return preview
    if deadline is not None and time.monotonic() >= deadline:
        updated = dict(preview)
        updated["conflicts"] = _mark_conflict_preview_truncated(
            preview.get("conflicts")
        )
        return updated
    if name == "calendar_add":
        conflicts = _calendar_add_conflicts(params, deadline=deadline)
    else:
        conflicts = _invite_conflicts(
            snapshot if isinstance(snapshot, dict) else {},
            deadline=deadline,
        )
    updated = dict(preview)
    updated["conflicts"] = conflicts
    return updated
