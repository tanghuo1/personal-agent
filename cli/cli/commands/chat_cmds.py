"""会话快照、恢复、清空、撤销与退出命令。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .base import (
    _CHAT_USAGE,
    _RESUME_USAGE,
    CommandContext,
    CommandOutcome,
    _error_text,
    logger,
)
from .basic import _fmt_time



def cmd_chat(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/chat save <标签> | /chat list：会话快照（P0 #7）。"""
    from agent import memory

    parts = (args or "").split(None, 1)
    sub = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""

    if sub == "save":
        return _chat_save(rest, ctx)
    if sub == "list":
        return _chat_list()
    return CommandOutcome(output=_CHAT_USAGE)


def _chat_save(tag: str, ctx: CommandContext | None = None) -> CommandOutcome:
    """/chat save <标签>：保存当前历史 + 待办 + 模型到快照。"""
    from agent import memory

    if not tag:
        return CommandOutcome(output="用法：/chat save <标签>（标签见下）\n" "/chat save work-20261201")
    save_kwargs: dict[str, Any] = {}
    session = getattr(ctx, "session", None) if ctx is not None else None
    history_getter = getattr(session, "history_entries", None)
    if callable(history_getter):
        try:
            save_kwargs["history"] = [
                dict(item)
                for item in history_getter()
                if isinstance(item, dict)
            ]
        except Exception as exc:  # noqa: BLE001 - 读取失败转可读提示
            return CommandOutcome(output=f"保存会话快照失败：{_error_text(exc)}")
    model_getter = getattr(session, "current_model", None)
    if callable(model_getter):
        try:
            save_kwargs["model"] = str(model_getter() or "").strip()
        except Exception as exc:  # noqa: BLE001 - 读取失败转可读提示
            return CommandOutcome(output=f"保存会话快照失败：{_error_text(exc)}")
    try:
        summary = memory.save_session(tag, **save_kwargs)
    except ValueError as exc:  # 非法标签：直接拒绝，不写文件
        return CommandOutcome(output=f"拒绝保存：{exc}")
    except Exception as exc:  # noqa: BLE001 - 写入失败转可读提示
        return CommandOutcome(output=f"保存会话快照失败：{_error_text(exc)}")

    model = summary.get("model") or "(未设置)"
    return CommandOutcome(
        output=(
            f"已保存会话快照「{summary.get('tag')}」（{_fmt_time(summary.get('saved_at'))}）：\n"
            f"  历史：{summary.get('history_count')} 条 · "
            f"待办：{summary.get('todos_count')} 条 · 模型：{model}\n"
            f"  文件：{summary.get('path')}"
        )
    )


def _chat_list() -> CommandOutcome:
    """/chat list：列出全部会话快照。"""
    from agent import memory

    try:
        items = memory.list_sessions()
        directory = memory.sessions_dir()
    except Exception as exc:  # noqa: BLE001 - 读取失败转可读提示
        return CommandOutcome(output=f"读取会话快照失败：{_error_text(exc)}")
    if not items:
        return CommandOutcome(
            output=f"还没有会话快照（目录：{directory}）。用 /chat save <标签> 保存当前会话。"
        )

    lines = [f"会话快照（{len(items)} 个，目录：{directory}）："]
    for item in items:
        broken = "  [文件损坏]" if not item.get("valid", True) else ""
        model = item.get("model") or "(未设置)"
        lines.append(
            f"  {item.get('tag'):<20} {_fmt_time(item.get('saved_at'))}  "
            f"历史 {item.get('history_count')} 条 · 待办 {item.get('todos_count')} 条 · "
            f"模型 {model}{broken}"
        )
    return CommandOutcome(output="\n".join(lines))


def cmd_resume(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/resume <标签>：把快照的历史/待办写回数据目录，并把模型写回当前会话。"""
    from agent import memory

    tag = (args or "").strip()
    if not tag:
        return CommandOutcome(output=f"{_RESUME_USAGE}\n{_available_tags()}")

    restore_kwargs: dict[str, Any] = {}
    session = getattr(ctx, "session", None)
    history_target = getattr(session, "history_path", None)
    model_setter = getattr(session, "set_model", None)
    if history_target is not None and callable(model_setter):
        restore_kwargs["history_target"] = Path(history_target)
        restore_kwargs["apply_model"] = model_setter
    try:
        summary = memory.restore_session(tag, **restore_kwargs)
    except ValueError as exc:  # 非法标签或快照损坏
        return CommandOutcome(output=f"拒绝恢复：{exc}")
    except FileNotFoundError as exc:
        return CommandOutcome(output=f"恢复失败：{exc}")
    except Exception as exc:  # noqa: BLE001 - 恢复失败转可读提示
        return CommandOutcome(output=f"恢复会话快照失败：{_error_text(exc)}")

    _sync_session_after_resume(ctx)

    model = summary.get("model") or ""
    if not model:
        model_text = "快照未记录模型，当前会话模型保持不变"
    elif summary.get("model_applied"):
        model_text = f"{model}（已写入当前会话，未改动配置文件）"
    else:
        model_text = f"{model}（写回当前会话失败，沿用原模型）"

    lines = [
        f"已恢复会话快照「{summary.get('tag')}」（保存于 {_fmt_time(summary.get('saved_at'))}）：",
        f"  历史：{summary.get('history_count')} 条 · 待办：{summary.get('todos_count')} 条",
        f"  模型：{model_text}",
    ]
    backups = summary.get("backups") or []
    if backups:
        lines.append("  覆盖前备份：" + "、".join(str(item) for item in backups))
    else:
        lines.append("  覆盖前备份：无（原数据文件不存在）")
    lines.append("  后续对话将按恢复后的历史与待办进行。")
    return CommandOutcome(output="\n".join(lines))


def _available_tags() -> str:
    """列出可用快照标签（/resume 无参时提示用）。"""
    from agent import memory

    try:
        items = memory.list_sessions()
    except Exception:  # noqa: BLE001 - 提示失败不影响主流程
        return ""
    if not items:
        return "当前没有可用快照（先用 /chat save <标签> 保存）。"
    tags = ", ".join(str(item.get("tag")) for item in items[:20])
    return f"可用快照：{tags}"


def _sync_session_after_resume(ctx: CommandContext) -> None:
    """恢复后清空会话内存消息，让后续轮次直接读恢复后的 history.json。

    ``cli.app`` 的 ``Session`` 在 ``/clear`` 后会用内存消息覆盖文件历史；
    恢复快照时要反过来，把覆盖标记和内存消息一并清掉。
    """
    session = getattr(ctx, "session", None)
    if session is None:
        return
    restored_hook = getattr(session, "on_history_restored", None)
    if callable(restored_hook):
        try:
            restored_hook()
        except Exception as exc:  # noqa: BLE001 - 会话同步失败不影响已恢复的数据
            logger.warning("恢复后同步会话上下文失败：%s", exc)
        return
    try:
        if hasattr(session, "clear"):
            session.clear()
        if hasattr(session, "cleared"):
            session.cleared = False
        if hasattr(session, "messages"):
            session.messages = []
    except Exception as exc:  # noqa: BLE001 - 会话同步失败不影响已恢复的数据
        from agent.logging_setup import get_logger

        get_logger("cli").warning("恢复后同步会话上下文失败：%s", exc)


def cmd_clear(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/clear：清空当前会话上下文，不删除已持久化的历史 JSON。"""
    if ctx.session is None or not hasattr(ctx.session, "clear"):
        return CommandOutcome(output="当前没有可清空的会话上下文。")
    ctx.session.clear()
    surface = getattr(ctx, "surface", "cli") or "cli"
    if surface != "desktop":
        # F4：/clear 同时重置会话累计用量（不影响持久化文件）。
        # B1：桌面端 daemon 的累计用量是进程级、跨会话共享的，桌面 /clear 不得清它。
        try:
            from agent import llm

            llm.reset_usage()
        except Exception:  # noqa: BLE001 - 用量模块不可用不影响清空会话
            pass
    if surface == "desktop":
        output = "已清空当前会话上下文。"
    else:
        output = "已清空当前会话上下文（data/history.json 保留，未删除）。"
    return CommandOutcome(output=output, session_cleared=True)


def _undo_session_id(ctx: CommandContext) -> str | None:
    """从命令上下文取当前会话 id（CLI 与桌面端适配器属性名不同）。"""
    session = getattr(ctx, "session", None)
    for attr in ("session_id", "id"):
        value = getattr(session, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def cmd_undo(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """F13 ``/undo``：列出最近一轮文件改动清单，``/undo confirm`` 确认恢复。"""
    try:
        from agent import file_history
    except Exception as exc:  # noqa: BLE001 - 模块异常降级为可读提示
        return CommandOutcome(output=f"文件历史模块不可用：{_error_text(exc)}")
    tokens = str(args or "").strip().lower().split()
    confirmed = any(
        token
        in {"confirm", "--confirm", "yes", "--yes", "-y", "y", "确认", "确定", "true"}
        for token in tokens
    )
    session_id = _undo_session_id(ctx)
    if not confirmed:
        manifest = file_history.latest_turn(session_id=session_id)
        if manifest is None:
            return CommandOutcome(output="没有可撤销的文件改动。")
        plan = file_history.plan_undo(manifest)
        file_history.remember_pending(session_id, str(manifest.get("turn_id")))
        text = file_history.format_plan(manifest, plan)
        text += "\n确认后输入 /undo confirm 执行恢复（确认前不会修改任何文件）。"
        return CommandOutcome(output=text)

    pending_turn = file_history.pop_pending(session_id)
    manifest = (
        file_history.load_manifest(pending_turn) if pending_turn else None
    )
    if manifest is not None and session_id:
        manifest_session = str(manifest.get("session_id") or "")
        if manifest_session and manifest_session != session_id:
            manifest = None
    if manifest is None:
        # B2：没有待确认清单时，带确认词也只列清单，不得直接回退。
        manifest = file_history.latest_turn(session_id=session_id)
        if manifest is None:
            return CommandOutcome(output="没有可撤销的文件改动。")
        plan = file_history.plan_undo(manifest)
        file_history.remember_pending(session_id, str(manifest.get("turn_id")))
        text = file_history.format_plan(manifest, plan)
        text += "\n确认后输入 /undo confirm 执行恢复（确认前不会修改任何文件）。"
        return CommandOutcome(output=text)

    plan = file_history.plan_undo(manifest)
    listing = file_history.format_plan(manifest, plan)
    result = file_history.apply_undo(manifest, plan)
    output = f"{listing}\n{file_history.format_result(result)}"

    # F11：恢复本身也写操作记录（失败不影响命令输出）。
    session_for_record = session_id or manifest.get("session_id")
    try:
        from daemon import actions as actions_store

        status = "ok" if result.get("ok") else "error"
        paths = [str(item.get("relativePath") or "") for item in plan]
        target_text = ", ".join(path for path in paths if path)
        actions_store.record_action(
            "undo",
            {
                "turn_id": manifest.get("turn_id"),
                "session_id": session_for_record,
            },
            {"ok": status == "ok", "data": result},
            ["write_workspace", "delete"],
            summary=(
                f"撤销回合 {manifest.get('turn_id')} 的文件改动："
                f"还原 {len(result.get('restored') or [])} 个，"
                f"删除 {len(result.get('deleted') or [])} 个，"
                f"跳过 {len(result.get('skipped') or [])} 个"
            ),
            target=(
                target_text or str(manifest.get("turn_id") or "")
            )[:200],
            session_id=session_for_record,
            turn_id=str(manifest.get("turn_id") or ""),
            approved_by="user",
            result_status=status,
        )
    except Exception as exc:  # noqa: BLE001 - 记录失败不影响恢复结果
        logger.warning("写入 /undo 操作记录失败：%s", exc)
    return CommandOutcome(output=output)


def cmd_exit(ctx: CommandContext, args: str = "") -> CommandOutcome:
    """/exit：退出 CLI。"""
    return CommandOutcome(output="再见。", exit_requested=True)


# ---------------------------------------------------------------------------
# W4 阶段 V：后台任务 /tasks 与多会话 /session
# ---------------------------------------------------------------------------
