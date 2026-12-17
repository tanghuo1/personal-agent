"""定时任务工具：创建 / 列出 / 删除 cron 定时任务。

直接读写 :class:`daemon.schedule.ScheduleStore`（SQLite 表 ``schedules``），
不经过 HTTP；数据库文件与 daemon 共用（``DATA_DIR/daemon/events.db``），
因此工具创建的定时任务会被 daemon 的 tick 循环按时触发。
"""
from __future__ import annotations

import time
from typing import Any

from daemon.schedule import (
    ScheduleStore,
    default_db_path,
    next_run,
    parse_cron,
)

from . import fail, ok

# cron 段名英文 → 中文，用于把 parse_cron 的报错转成用户可读的中文提示。
_FIELD_ZH = {
    "minute": "分钟",
    "hour": "小时",
    "day-of-month": "日",
    "month": "月",
    "day-of-week": "周",
}
_DEFAULT_SESSION = "default"


def _store() -> ScheduleStore:
    """返回与 daemon 共用的定时任务存储。"""
    return ScheduleStore(default_db_path())


def _current_session() -> str:
    """从调用栈上的 TurnContext 取会话 id；取不到时回落 ``default``。"""
    try:
        from .file_tools import _session_from_call_stack

        session_id = _session_from_call_stack()
    except Exception:  # noqa: BLE001 - 取不到就回落默认会话
        session_id = None
    return session_id or _DEFAULT_SESSION


def _readable_cron_error(exc: Exception) -> str:
    """把 cron 解析错误中的英文段名替换为中文，便于模型和用户理解。"""
    message = str(exc)
    for english, chinese in _FIELD_ZH.items():
        message = message.replace(f"（{english}）", f"（{chinese}）")
    return message


def schedule_create(
    cron: Any = None,
    prompt: str | None = None,
    name: str | None = None,
) -> dict:
    """创建一条 cron 定时任务。

    支持两种调用方式：
    - 注册表：``schedule_create({"cron": ..., "prompt": ..., "name": ...})``
    - 直接：``schedule_create("0 8 * * *", "每天早上汇报天气", name="晨报")``
    """
    if isinstance(cron, dict):
        params = cron
        cron = params.get("cron")
        prompt = params.get("prompt")
        name = params.get("name")
    if not isinstance(cron, str) or not cron.strip():
        return fail("cron 不能为空，必须是 5 段表达式（分 时 日 月 周）")
    if not isinstance(prompt, str) or not prompt.strip():
        return fail("prompt 不能为空")
    if name is not None and not isinstance(name, str):
        return fail("name 必须是字符串")
    cron = cron.strip()
    prompt = prompt.strip()
    label = name.strip() if isinstance(name, str) else ""

    try:
        parse_cron(cron)
    except ValueError as exc:
        return fail(f"cron 表达式非法：{_readable_cron_error(exc)}")

    now = time.time()
    next_at = next_run(cron, now)
    if next_at is None:
        return fail(f"cron 表达式永远不会触发（例如 2 月 31 日）：{cron!r}")

    try:
        row = _store().create(
            _current_session(),
            prompt,
            cron,
            now=now,
            name=label,
            created_by="agent",
        )
    except ValueError as exc:
        return fail(_readable_cron_error(exc))
    except Exception as exc:  # noqa: BLE001 - 存储失败返回可读错误
        return fail(f"保存定时任务失败：{exc}")

    return ok(
        {
            "id": row["id"],
            "name": row["name"],
            "cron": row["cron"],
            "next_run_at": row["next_run_at"],
            "created_by": row["created_by"],
        },
        f"已创建定时任务：{row['cron']}",
    )


def schedule_list(params: Any = None) -> dict:
    """列出全部定时任务（只读）。支持无参或 ``schedule_list({})``。"""
    if params is not None and not isinstance(params, dict):
        return fail("params 必须是 dict 类型")
    try:
        rows = _store().list()
    except Exception as exc:  # noqa: BLE001
        return fail(f"读取定时任务失败：{exc}")
    items = [
        {
            "id": row["id"],
            "name": row["name"],
            "cron": row["cron"],
            "created_by": row["created_by"],
            "enabled": row["enabled"],
            "next_run_at": row["next_run_at"],
            "last_run_at": row["last_run_at"],
        }
        for row in rows
    ]
    return ok({"schedules": items, "count": len(items)}, f"共 {len(items)} 个定时任务")


def schedule_delete(params_or_id: Any = None, *, id: str | None = None) -> dict:
    """按 id 删除一条定时任务。

    支持注册表 ``schedule_delete({"id": ...})`` 与直接 ``schedule_delete("abc")``。
    """
    schedule_id: Any = id
    if isinstance(params_or_id, dict):
        schedule_id = params_or_id.get("id")
    elif params_or_id is not None:
        schedule_id = params_or_id
    if not isinstance(schedule_id, str) or not schedule_id.strip():
        return fail("id 必须是非空字符串")
    schedule_id = schedule_id.strip()
    try:
        deleted = _store().delete(schedule_id)
    except Exception as exc:  # noqa: BLE001
        return fail(f"删除定时任务失败：{exc}")
    if not deleted:
        return fail(f"未找到 id 为 {schedule_id} 的定时任务")
    return ok({"id": schedule_id, "deleted": True}, f"已删除定时任务：{schedule_id}")


__all__ = [
    "schedule_create",
    "schedule_list",
    "schedule_delete",
]
