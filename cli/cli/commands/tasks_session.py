"""后台任务 /tasks 与多会话 /session 命令。"""

from __future__ import annotations

import math
from typing import Any

from .base import (
    _SESSION_USAGE,
    _TASKS_USAGE,
    CommandContext,
    CommandOutcome,
    _error_text,
    logger,
)


def _tasks_module() -> Any:
    """延迟导入后台任务模块（模块缺失时返回 ``None``，由调用方降级）。"""
    try:
        from agent import tasks as tasks_module

        return tasks_module
    except Exception as exc:  # noqa: BLE001 - 任务模块不可用时降级为可读提示
        logger.warning("后台任务模块不可用：%s", exc)
        return None


def _fmt_seconds(value: object) -> str:
    """耗时（秒）→ ``x.xs``；缺失返回 ``-``。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "-"
    if isinstance(value, float) and not math.isfinite(value):
        return "-"
    return f"{float(value):.1f}s"


def cmd_tasks(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/tasks [show <id>]：列出后台任务或输出某个任务的尾部。"""
    tasks_module = _tasks_module()
    if tasks_module is None:
        return CommandOutcome(output="后台任务模块暂不可用。")
    manager = tasks_module.get_manager()
    parts = str(args or "").split()
    if not parts:
        items = manager.tasks()
        if not items:
            return CommandOutcome(
                output=(
                    "当前没有后台任务。\n"
                    "让模型调用 run_in_background 工具（需 PERMISSION_MODE=auto）即可提交。"
                )
            )
        lines = [
            f"后台任务（{len(items)} 个；并发上限 {manager.max_tasks}，"
            f"单任务超时 {manager.timeout_s:.0f} 秒）："
        ]
        for task in items:
            lines.append(
                f"  {task.id:<8} {task.status_label:<4} {_fmt_seconds(task.duration_s):>7}  "
                f"{tasks_module.summarize_command(task.command)}"
            )
        lines.append("用 /tasks show <id> 查看输出尾部。")
        return CommandOutcome(output="\n".join(lines))

    sub = parts[0].lower()
    if sub not in {"show", "log", "logs"}:
        return CommandOutcome(output=_TASKS_USAGE)
    if len(parts) < 2:
        ids = ", ".join(task.id for task in manager.tasks()) or "（无）"
        return CommandOutcome(output=f"{_TASKS_USAGE}\n可用任务：{ids}")
    task = manager.get(parts[1])
    if task is None:
        ids = ", ".join(item.id for item in manager.tasks()) or "（无）"
        return CommandOutcome(
            output=f"没有找到后台任务 {parts[1]}。当前任务：{ids}"
        )

    lines = [
        f"后台任务 {task.id} · {task.status_label} · 耗时 {_fmt_seconds(task.duration_s)}",
        f"  命令：{task.command}",
    ]
    if task.exit_code is not None:
        lines.append(f"  退出码：{task.exit_code}")
    if task.error:
        lines.append(f"  失败原因：{task.error}")
    output = task.output.strip()
    if output:
        lines.append("  输出尾部：")
        lines.extend(f"    {row}" for row in output.splitlines())
    elif task.status in {tasks_module.STATUS_QUEUED, tasks_module.STATUS_RUNNING}:
        lines.append("  输出尾部：（任务还在运行，尚无输出）")
    else:
        lines.append("  输出尾部：（无输出）")
    return CommandOutcome(output="\n".join(lines))


def _session_manager(ctx: CommandContext) -> Any:
    """取会话管理器（上下文优先，其次进程内单例）。"""
    manager = getattr(ctx, "session_manager", None)
    if manager is not None:
        return manager
    from .. import sessions as sessions_module

    return sessions_module.get_manager()


def _session_switch_notice(manager: Any, chat: Any) -> str:
    """切换后的一行提示（会话名、历史条数、历史文件）。"""
    count = manager.history_count(chat)
    model = chat.active_model or "默认模型"
    return (
        f"已切换到会话 {chat.id}（{chat.label}）：历史 {count} 条，模型 {model}。\n"
        f"  历史文件：{chat.history_file}\n"
        "  待办、事实记忆与偏好仍为全局共享（不按会话隔离）。"
    )


def cmd_session(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/session [new|list|switch]：多会话查看、新建与切换。"""
    manager = _session_manager(ctx)
    parts = str(args or "").strip().split(None, 1)
    sub = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""

    if not sub:
        chat = manager.current()
        return CommandOutcome(
            output=(
                f"当前会话：{chat.id}（{chat.label}）· 历史 {manager.history_count(chat)} 条\n"
                f"{_SESSION_USAGE}"
            )
        )

    if sub in {"list", "ls"}:
        from .. import sessions as sessions_module

        current = manager.current()
        items = manager.sessions()
        lines = [f"会话（{len(items)} 个，* 为当前）："]
        for chat in items:
            lines.append(
                sessions_module.format_session_line(
                    chat,
                    current=chat.id == current.id,
                    history_count=manager.history_count(chat),
                )
            )
        lines.append("切换：/session switch <id|名称>；新建：/session new [名称]")
        return CommandOutcome(output="\n".join(lines))

    if sub == "new":
        chat = manager.create(rest or None)
        chat = manager.activate(chat)
        _apply_session_to_context(ctx, manager, chat)
        return CommandOutcome(
            output=f"已新建并切换到会话 {chat.id}（{chat.label}）。\n"
            "  新会话有独立的对话历史与会话模型；待办、事实记忆与偏好共享。",
            session_id=chat.id,
        )

    if sub in {"switch", "use", "select"}:
        if not rest:
            return CommandOutcome(output=_SESSION_USAGE)
        try:
            chat = manager.switch(rest)
        except ValueError as exc:
            return CommandOutcome(output=str(exc))
        except Exception as exc:  # noqa: BLE001 - 切换失败转可读提示
            return CommandOutcome(output=f"切换会话失败：{_error_text(exc)}")
        _apply_session_to_context(ctx, manager, chat)
        return CommandOutcome(
            output=_session_switch_notice(manager, chat),
            session_id=chat.id,
        )

    return CommandOutcome(output=_SESSION_USAGE)


def _apply_session_to_context(ctx: CommandContext, manager: Any, chat: Any) -> None:
    """把切换结果应用到会话对象与界面（Transcript 交换由回调完成）。"""
    session = getattr(ctx, "session", None)
    apply = getattr(session, "apply_chat_session", None)
    if callable(apply):
        try:
            apply(chat)
        except Exception as exc:  # noqa: BLE001 - 会话对象不同步不影响切换
            logger.warning("应用会话到会话对象失败：%s", exc)
    hook = getattr(ctx, "on_session_switch", None)
    if callable(hook):
        try:
            hook(chat)
        except Exception as exc:  # noqa: BLE001 - 界面回调失败不影响切换
            logger.warning("会话切换回调失败：%s", exc)


# 命令名 → 处理函数（从 commands_core 单一来源生成）
